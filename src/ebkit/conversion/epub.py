"""EPUB 3 生成：按阅读顺序写入流式文字、图表和公式，维护两套导航。

由网页转换工作台共享调用，只依赖标准库：

* 按章节和大小分包，原书页码成为不强制分页的定位标记。图片按正文位置直接显示。
* 目录接受 PyMuPDF 的 ``[level, title, page]`` 列表（level 从 1 起、page 为
  1-based 物理页），输出嵌套 ``<ol>`` 的 EPUB 3 导航文档；同时写一份层级
  相同的 EPUB 2 兼容 ``toc.ncx``（OPF 的 spine 通过 ``toc="ncx"`` 引用），
  供旧阅读器与 PyMuPDF 回读。越界页与非法条目被跳过，不产生坏链接。
* 长书逐页生成、逐页写入 ZIP，不同时保留全部页面 XHTML 或原图字节；
  先写同目录临时文件，成功后原子替换目标，失败不留下半成品。
"""

from __future__ import annotations

import os
import re
import tempfile
import uuid
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

__all__ = ["write_epub"]

_MIMETYPE = "application/epub+zip"
_OPF_PATH = "OEBPS/content.opf"

_CONTAINER_XML = """<?xml version="1.0" encoding="utf-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

_STYLE_CSS = """@charset "UTF-8";

body {
  margin: 0;
  padding: 0;
  font-family: "Noto Serif CJK SC", "Source Han Serif SC", "Songti SC", "Songti TC", "SimSun", "NSimSun", Georgia, "Times New Roman", serif;
  line-height: 1.75;
  overflow-wrap: break-word;
  word-wrap: break-word;
}

.page {
  margin: 0 auto;
  padding: 0.6em 0.9em;
  max-width: 44em;
}

.page-number {
  margin: 0 0 1.2em;
  font-family: "Helvetica Neue", Arial, "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
  font-size: 0.8em;
  line-height: 1.4;
  color: #666666;
  text-align: right;
}

.page-text p {
  margin: 0 0 0.65em;
  text-indent: 0;
}

.page-text p:last-child {
  margin-bottom: 0;
}

.flow { max-width: 40em; margin: 0 auto; padding: 0.5em 0.7em; }
.flow p { margin: 0 0 0.75em; orphans: 2; widows: 2; }
.flow h1, .flow h2, .flow h3, .flow h4, .flow h5, .flow h6 { margin: 1.2em 0 0.75em; line-height: 1.35; break-after: avoid; }
.flow h1 { font-size: 1.6em; }
.flow h2 { font-size: 1.4em; }
.flow h3 { font-size: 1.25em; }
.flow h4 { font-size: 1.12em; }
.flow h5 { font-size: 1em; }
.flow h6 { font-size: 0.95em; }
.flow figure { margin: 1.15em auto; text-align: center; break-inside: avoid; page-break-inside: avoid; }
.flow img { max-width: 100%; height: auto; object-fit: contain; }
.flow .caption, .flow figcaption { font-size: 0.89em; text-align: center; line-height: 1.45; break-before: avoid; }
.flow figcaption { margin-top: 0.35em; }
.flow ul, .flow ol { margin: 0.6em 0 0.75em; padding-left: 1.7em; }
.flow li { margin: 0.2em 0; }
.flow ol.list-plain { list-style: none; padding-left: 0; }
.flow ol.list-plain > li { padding-left: 1.8em; text-indent: -1.8em; }
.flow .list-marker { display: inline-block; width: 1.8em; text-indent: 0; }
.flow blockquote.quote { margin: 0.9em 0 0.9em 1.1em; padding-left: 0.9em; border-left: 0.22em solid #b9c6c3; color: #3a3a3a; }
.flow .footnote { margin: 0.9em 0; padding-top: 0.35em; border-top: 1px solid #d5dcda; font-size: 0.88em; line-height: 1.55; color: #444444; }
.flow .list { margin-left: 1.25em; text-indent: -1em; }
.flow pre { white-space: pre-wrap; overflow-wrap: anywhere; font: 0.9em/1.48 monospace; }
.flow sup, .flow sub { font-size: 0.75em; line-height: 0; }
.flow .table-wrap { margin: 1em 0; overflow-x: auto; }
.flow table { margin: auto; border-collapse: collapse; max-width: 100%; width: 100%; font-size: 0.91em; }
.flow td, .flow th { padding: 0.3em 0.45em; border: 1px solid #899895; text-align: left; overflow-wrap: anywhere; }
.flow th { font-weight: bold; }
.flow .formula img, .flow .table img { background-color: white; }
.flow .math-inline { vertical-align: middle; background-color: white; }
.flow math { display: none; }
@supports (math-style: normal) {
  .flow math { display: inline math; }
  .flow math[display="block"] { display: block math; }
  .flow math + img { display: none; }
}

.page-image-only {
  margin: 0;
  padding: 0;
  text-align: center;
}

.page-image-only img {
  display: block;
  max-width: 100%;
  height: auto;
  margin: 0 auto;
}

nav ol {
  margin: 0.2em 0;
  padding-left: 1.4em;
  list-style: none;
}

nav > ol {
  padding-left: 0;
}

nav li {
  margin: 0.28em 0;
  line-height: 1.5;
}

nav a {
  color: #24527a;
  text-decoration: none;
}

nav h1 {
  margin: 0.5em 0 0.8em;
  font-size: 1.4em;
  line-height: 1.4;
}
"""

#: XML 1.0 允许的字符之外的字符（控制字符、代理项等）会让解析器直接报错。
_INVALID_XML_CHARS = re.compile(
    "[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]"
)

#: BCP 47 的宽松校验：语言标签不合法时回退 und，保证 OPF / xml:lang 合法。
_BCP47 = re.compile(r"^[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*$")

_ZH_LABELS = {
    "contents": "目录",
    "page": "第 {n} 页",
    "image_link": "查看本页原图",
    "image_alt": "第 {n} 页原图",
    "body": "正文",
    "untitled": "未命名",
}

_EN_LABELS = {
    "contents": "Contents",
    "page": "Page {n}",
    "image_link": "View the original page image",
    "image_alt": "Original page {n}",
    "body": "Body",
    "untitled": "Untitled",
}


def _clean(value: object) -> str:
    """转成 XML 1.0 可接受的文本：换行归一、换页符当换行、其余非法字符删除。"""
    text = str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x0c", "\n")
    return _INVALID_XML_CHARS.sub("", text)


def _normalize_language(value: object) -> str:
    lang = str(value or "").strip()
    return lang if _BCP47.fullmatch(lang) else "und"


def _labels(lang: str) -> dict[str, str]:
    if lang.lower().startswith("zh") or lang.lower() == "und":
        return _ZH_LABELS
    return _EN_LABELS


def _page_name(number: int, width: int) -> str:
    return f"page-{number:0{width}d}.xhtml"


def _image_name(number: int, width: int) -> str:
    return f"page-{number:0{width}d}.jpg"


def _page_href(number: int, width: int) -> str:
    return f"text/{_page_name(number, width)}"


def _paragraphs(text: str) -> list[list[str]]:
    """按空行分段、段内按行拆分；只去掉行尾空白，保留缩进。"""
    paragraphs: list[list[str]] = []
    current: list[str] = []
    for raw_line in text.split("\n"):
        line = raw_line.rstrip()
        if not line.strip():
            if current:
                paragraphs.append(current)
                current = []
            continue
        current.append(line)
    if current:
        paragraphs.append(current)
    return paragraphs


def _render_text(text: str) -> str:
    blocks: list[str] = []
    for lines in _paragraphs(text):
        joined = re.sub(r'(?<=[\u3400-\u9fff，。])\n(?=[\u3400-\u9fff])', '', '\n'.join(lines))
        blocks.append(f"    <p>{escape(joined)}</p>")
    return "\n".join(blocks)


def _page_body(
    number: int,
    *,
    text: str,
    image_href: str | None,
    labels: dict[str, str],
    width: int,
) -> str:
    page_id = f"page-{number:0{width}d}"
    page_label = labels["page"].format(n=number)
    has_text = bool(text.strip())
    if not has_text and image_href is not None:
        # 纯图页：没有可重排文字，直接展示整页原图。
        alt = labels["image_alt"].format(n=number)
        return (
            f'<div class="page page-image-only" id="{page_id}">\n'
            f"  <img src={quoteattr(image_href)} alt={quoteattr(alt)}/>\n"
            "</div>"
        )
    lines = [
        f'<div class="page" id="{page_id}">',
        f'  <p class="page-number">{escape(page_label)}</p>',
    ]
    if has_text:
        lines.append('  <div class="page-text">')
        lines.append(_render_text(text))
        lines.append("  </div>")
    if image_href is not None:
        alt = labels['image_alt'].format(n=number)
        lines.append(
            f'<div class="page-image-only"><img src={quoteattr(image_href)} alt={quoteattr(alt)}/></div>'
        )
    lines.append("</div>")
    return "\n".join(lines)


def _xhtml(
    *,
    title: str,
    lang: str,
    css_href: str,
    body: str,
    body_class: str = "",
) -> str:
    body_class_attr = f" class={quoteattr(body_class)}" if body_class else ""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<!DOCTYPE html>\n"
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops" '
        f"xml:lang={quoteattr(lang)} lang={quoteattr(lang)}>\n"
        "<head>\n"
        '  <meta charset="utf-8"/>\n'
        f"  <title>{escape(title)}</title>\n"
        f'  <link rel="stylesheet" type="text/css" href={quoteattr(css_href)}/>\n'
        "</head>\n"
        f"<body{body_class_attr}>\n{body}\n</body>\n"
        "</html>\n"
    )


@dataclass(slots=True)
class _TocNode:
    title: str
    href: str
    children: list[_TocNode] = field(default_factory=list)
    page: int | None = None


def _build_toc(
    toc: list[list],
    *,
    n_pages: int,
    width: int,
    labels: dict[str, str],
    targets: dict[int, str],
) -> list[_TocNode]:
    roots: list[_TocNode] = []
    # (声明的级别, 该层子节点列表)；声明级别只用于判断何时退回上层。
    stack: list[tuple[int, list[_TocNode]]] = [(0, roots)]
    for entry in toc or ():
        try:
            level = int(entry[0])
            raw_title = entry[1]
            page_no = int(entry[2])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if not 1 <= page_no <= n_pages:
            continue
        level = max(1, level)
        while len(stack) > 1 and stack[-1][0] >= level:
            stack.pop()
        title = "" if raw_title is None else _clean(raw_title).strip()
        if not title:
            title = labels["page"].format(n=page_no)
        node = _TocNode(title, targets[page_no], page=page_no)
        stack[-1][1].append(node)
        stack.append((level, node.children))
    if not roots:
        # EPUB 3 的 toc 导航至少要有一个条目；没有可用目录时指向正文第一页。
        roots.append(_TocNode(labels["body"], _page_href(1, width)))
    return roots


def _iter_toc_nodes(roots: list[_TocNode]):
    stack = list(reversed(roots))
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.children))


def _normalized_label(text):
    return re.sub(r"\s+", "", _clean(text)).casefold()


def _match_heading(title, available):
    """在候选标题中为书签标题找匹配；先精确，再有限度地包含匹配。"""
    needle = _normalized_label(title)
    if not needle:
        return None
    for index, (_, text) in enumerate(available):
        if _normalized_label(text) == needle:
            return index
    for index, (_, text) in enumerate(available):
        haystack = _normalized_label(text)
        if len(haystack) >= 4 and len(needle) >= 4 and (
            needle in haystack or haystack in needle
        ):
            return index
    return None


def _refine_toc_headings(roots, headings):
    """同页多条书签指向匹配的标题锚点；其余保持原页码链接不变。"""
    grouped: dict[int, list[_TocNode]] = {}
    for node in _iter_toc_nodes(roots):
        if node.page is not None:
            grouped.setdefault(node.page, []).append(node)
    for page, nodes in grouped.items():
        if len(nodes) < 2:
            continue
        available = list(headings.get(page) or ())
        if not available:
            continue
        for node in nodes:
            matched = _match_heading(node.title, available)
            if matched is None:
                continue
            heading_id, _ = available.pop(matched)
            base = node.href.partition('#')[0]
            node.href = f'{base}#{heading_id}'


def _render_toc_list(roots: list[_TocNode]) -> str:
    """迭代输出嵌套 <ol>（不递归，目录层级异常深时也不会栈溢出）。"""
    out: list[str] = ["<ol>"]
    stack: list[tuple[list[_TocNode], int]] = [(roots, 0)]
    while stack:
        nodes, index = stack[-1]
        if index >= len(nodes):
            stack.pop()
            # 当前层结束时：嵌套层还要同时关掉上一层 <li>。
            out.append("</ol></li>" if stack else "</ol>")
            continue
        node = nodes[index]
        stack[-1] = (nodes, index + 1)
        out.append(f"<li><a href={quoteattr(node.href)}>{escape(node.title)}</a>")
        if node.children:
            out.append("<ol>")
            stack.append((node.children, 0))
        else:
            out.append("</li>")
    return "".join(out)


def _toc_depth(roots: list[_TocNode]) -> int:
    """导航树的最大嵌套层数（NCX 的 dtb:depth 元数据）。"""
    depth = 0
    stack: list[tuple[_TocNode, int]] = [(node, 1) for node in roots]
    while stack:
        node, current = stack.pop()
        if current > depth:
            depth = current
        stack.extend((child, current + 1) for child in node.children)
    return max(depth, 1)


def _render_ncx_nav_map(roots: list[_TocNode]) -> str:
    """迭代输出 NCX navMap；id / playOrder 按文档顺序（深度优先）递增。"""
    out: list[str] = []
    order = 0
    # (节点, 是否关闭)；显式栈，目录极深时也不会递归溢出。
    stack: list[tuple[_TocNode | None, bool]] = [
        (node, False) for node in reversed(roots)
    ]
    while stack:
        node, closing = stack.pop()
        if closing:
            out.append("</navPoint>")
            continue
        assert node is not None
        order += 1
        out.append(
            f'<navPoint id="navPoint-{order}" playOrder="{order}">'
            f"<navLabel><text>{escape(node.title)}</text></navLabel>"
            f"<content src={quoteattr(node.href)}/>"
        )
        stack.append((node, True))
        stack.extend((child, False) for child in reversed(node.children))
    return "".join(out)


def _render_ncx(
    *,
    uid: str,
    title: str,
    author: str,
    language: str,
    roots: list[_TocNode],
) -> str:
    """EPUB 2 兼容的 NCX（与 nav.xhtml 共用同一棵导航树）。"""
    author_xml = (
        f"  <docAuthor><text>{escape(author)}</text></docAuthor>\n" if author else ""
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" '
        '"http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" '
        f"xml:lang={quoteattr(language)}>\n"
        "  <head>\n"
        f"    <meta name=\"dtb:uid\" content={quoteattr(uid)}/>\n"
        f'    <meta name="dtb:depth" content="{_toc_depth(roots)}"/>\n'
        '    <meta name="dtb:totalPageCount" content="0"/>\n'
        '    <meta name="dtb:maxPageNumber" content="0"/>\n'
        "  </head>\n"
        f"  <docTitle><text>{escape(title)}</text></docTitle>\n"
        f"{author_xml}"
        f"  <navMap>{_render_ncx_nav_map(roots)}</navMap>\n"
        "</ncx>\n"
    )


def _render_opf(
    *,
    identifier: str,
    title: str,
    author: str,
    language: str,
    modified: str,
    manifest: list[str],
    spine: list[str],
) -> str:
    creator = f"    <dc:creator>{escape(author)}</dc:creator>\n" if author else ""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
        f'unique-identifier="book-id" xml:lang={quoteattr(language)}>\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f'    <dc:identifier id="book-id">{escape(identifier)}</dc:identifier>\n'
        f"    <dc:title>{escape(title)}</dc:title>\n"
        f"{creator}"
        f"    <dc:language>{escape(language)}</dc:language>\n"
        f'    <meta property="dcterms:modified">{modified}</meta>\n'
        "  </metadata>\n"
        "  <manifest>\n"
        + "\n".join(manifest)
        + "\n  </manifest>\n"
        '  <spine toc="ncx">\n'
        + "\n".join(spine)
        + "\n  </spine>\n"
        "</package>\n"
    )


def _sections(pages, toc):
    """章节优先分包。空章节、按页导航及小节不额外切断正文。"""
    starts = {p for level, title, p in toc if level == 1 and not re.fullmatch(r'第\s*\d+\s*页', title)}
    begin = 1
    size = 0
    for n, page in enumerate(pages, 1):
        if n > begin and not page.get('continued_table') and (n in starts or size >= 80000 or n - begin >= 40):
            yield begin, n
            begin, size = n, 0
        size += len(page['text'])
    yield begin, len(pages) + 1


_MATHML_NS = "http://www.w3.org/1998/Math/MathML"
_MATHML_PREFIX = f"{{{_MATHML_NS}}}"
_MATHML_TEX_ENCODING = "application/x-tex"
_MATH_STATUSES = frozenset({"verified", "confirmed"})
_MATHML_ELEMENTS = frozenset({
    "mi", "mn", "mo", "ms", "mtext", "mspace", "mrow", "mfrac", "msqrt",
    "mroot", "mstyle", "merror", "mpadded", "mphantom", "mfenced", "menclose",
    "msub", "msup", "msubsup", "munder", "mover", "munderover",
    "mmultiscripts", "mprescripts", "none", "mtable", "mtr", "mlabeledtr",
    "mtd", "mstack", "mlongdiv", "msgroup", "msrow", "mscarries", "mscarry",
    "msline", "maligngroup", "malignmark",
})
_MATHML_ATTRS = frozenset({
    "accent", "accentunder", "align", "bevelled", "close", "columnalign",
    "columnlines", "columnspacing", "columnspan", "columnwidth", "denomalign",
    "depth", "dir", "display", "displaystyle", "equalcolumns", "equalrows",
    "fence", "form", "frame", "framespacing", "height", "indentalign",
    "indentshift", "indenttarget", "largeop", "length", "linebreak",
    "linethickness", "lquote", "lspace", "mathbackground", "mathcolor",
    "mathsize", "mathvariant", "maxsize", "maxwidth", "minlabelspacing",
    "minsize", "movablelimits", "notation", "numalign", "open", "rowalign",
    "rowlines", "rowspacing", "rowspan", "rquote", "rspace", "scriptlevel",
    "scriptminsize", "scriptsizemultiplier", "separator", "separators",
    "side", "stretchy", "symmetric", "voffset", "width",
})
_MATHML_ATTR_VALUE_BAD = re.compile(r"""[\x00-\x1f"'<>&\\;]""")
_MATHML_ATTR_URL = re.compile(r"(?i)(?:url\s*\(|javascript\s*:|data\s*:|expression\s*\()")
_MATHML_MAX_DEPTH = 64
_MATHML_MAX_NODES = 2000
_MATHML_MAX_MARKUP = 200_000
_MATHML_MAX_LATEX = 20_000


def _only_space(text):
    return not text or not text.strip()


def _serialize_math_element(element, state, depth):
    """校验一个 Presentation MathML 元素并返回安全 XML；不合法时返回 None。"""
    if depth > _MATHML_MAX_DEPTH:
        return None
    state[0] += 1
    if state[0] > _MATHML_MAX_NODES:
        return None
    tag = element.tag
    if not isinstance(tag, str) or not tag.startswith(_MATHML_PREFIX):
        return None
    name = tag[len(_MATHML_PREFIX):]
    if name not in _MATHML_ELEMENTS:
        return None
    attrs = []
    for key, value in element.attrib.items():
        if key not in _MATHML_ATTRS or not isinstance(value, str):
            return None
        if (
            not 1 <= len(value) <= 64
            or _MATHML_ATTR_VALUE_BAD.search(value)
            or _MATHML_ATTR_URL.search(value)
        ):
            return None
        attrs.append(f" {key}={quoteattr(_clean(value))}")
    parts = [f"<{name}{''.join(attrs)}>"]
    if element.text:
        parts.append(escape(_clean(element.text)))
    for child in element:
        serialized = _serialize_math_element(child, state, depth + 1)
        if serialized is None:
            return None
        parts.append(serialized)
        if child.tail:
            parts.append(escape(_clean(child.tail)))
    parts.append(f"</{name}>")
    return "".join(parts)


def _mathml_fragment(formula, display, alt):
    """仅在公式元数据可信且结构完整时返回内嵌 MathML；否则返回空串保留原图。"""
    if not isinstance(formula, dict) or display not in ("block", "inline"):
        return ""
    if formula.get("status") not in _MATH_STATUSES:
        return ""
    mode = formula.get("mode")
    if not isinstance(mode, str) or not mode.strip() or mode.strip().lower() == "image":
        return ""
    latex = formula.get("latex")
    if not isinstance(latex, str):
        return ""
    latex = _clean(latex)
    if not latex.strip() or len(latex) > _MATHML_MAX_LATEX:
        return ""
    markup = formula.get("mathml")
    if not isinstance(markup, str) or not markup.strip() or len(markup) > _MATHML_MAX_MARKUP:
        return ""
    upper = markup.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        return ""
    try:
        root = ET.fromstring(markup.encode("utf-8"))
    except (ET.ParseError, UnicodeError, ValueError):
        return ""
    if root.tag != _MATHML_PREFIX + "math" or root.attrib.get("display") != display:
        return ""
    if not set(root.attrib) <= {"display", "alttext"}:
        return ""
    if not _only_space(root.text) or len(root) != 1:
        return ""
    semantics = root[0]
    if semantics.tag != _MATHML_PREFIX + "semantics":
        return ""
    if semantics.attrib or not _only_space(semantics.text) or not _only_space(semantics.tail):
        return ""
    children = list(semantics)
    if not children or any(not _only_space(child.tail) for child in children):
        return ""
    expression = children[0]
    if expression.tag == _MATHML_PREFIX + "annotation":
        return ""
    annotations = children[1:]
    if any(annotation.tag != _MATHML_PREFIX + "annotation" for annotation in annotations):
        return ""
    tex_texts = []
    for annotation in annotations:
        if set(annotation.attrib) != {"encoding"} or len(annotation):
            return ""
        encoding = annotation.attrib.get("encoding", "")
        if not isinstance(encoding, str) or not encoding.strip():
            return ""
        if encoding.strip().lower() == _MATHML_TEX_ENCODING:
            tex_texts.append(annotation.text or "")
    if not tex_texts:
        return ""
    expected = re.sub(r"\s+", " ", latex).strip()
    if any(re.sub(r"\s+", " ", text).strip() != expected for text in tex_texts):
        return ""
    state = [0]
    body = _serialize_math_element(expression, state, 1)
    if body is None:
        return ""
    return (
        f'<math xmlns="{_MATHML_NS}" display="{display}" '
        f'alttext={quoteattr(_clean(alt or ""))}><semantics>{body}'
        f'<annotation encoding="{_MATHML_TEX_ENCODING}">{escape(latex)}</annotation>'
        "</semantics></math>"
    )


def _register_scripts(zf, manifest, block, seen):
    """把块内行内数学图写入 ZIP 与 manifest（同一图片只写一次）。"""
    for entry in (block.get('scripts') or {}).values():
        try:
            tag, value = entry
        except (TypeError, ValueError):
            continue
        if tag != 'math' or not isinstance(value, dict) or 'image' not in value:
            continue
        image = value['image']
        name = image.name
        if name in seen:
            continue
        seen.add(name)
        zf.write(image, 'OEBPS/images/' + name, compress_type=zipfile.ZIP_STORED)
        manifest.append(
            f'    <item id={quoteattr(image.stem)} href={quoteattr("images/" + name)} '
            'media-type="image/png"/>'
        )


def _inline_parts(text, scripts):
    rendered = escape(_clean(text))
    for marker, entry in (scripts or {}).items():
        try:
            tag, value = entry
        except (TypeError, ValueError):
            continue
        if tag in ('sup', 'sub'):
            rendered = rendered.replace(marker, f'<{tag}>{escape(_clean(value))}</{tag}>')
        elif tag == 'math' and isinstance(value, dict) and 'image' in value:
            image = value['image']
            try:
                em = float(value.get('em', 1))
            except (TypeError, ValueError):
                em = 1.0
            rendered = rendered.replace(
                marker,
                _mathml_fragment(value.get('formula'), 'inline', '行内公式')
                + f'<img class="math-inline" src={quoteattr("../images/" + image.name)} '
                f'style="width:{max(0.1, em):g}em" alt={quoteattr("行内公式")}/>',
            )
    return rendered


def _inline(block):
    return _inline_parts(block.get('text', ''), block.get('scripts'))


def _plain_text(block):
    """块的纯文字（替换行内脚本占位符），用于 alt 和标题匹配。"""
    text = str(block.get('text', ''))
    for marker, entry in (block.get('scripts') or {}).items():
        try:
            tag, value = entry
        except (TypeError, ValueError):
            continue
        if tag in ('sup', 'sub'):
            replacement = value
        elif tag == 'math' and isinstance(value, dict):
            replacement = value.get('text', '')
        else:
            replacement = ''
        text = text.replace(marker, '' if replacement is None else str(replacement))
    return _clean(text)


def _heading_level(block):
    """标题级别 1..6；未提供或无法解析时保持原来的 h2。"""
    raw = block.get('level')
    if raw is None:
        return 2
    try:
        level = int(raw)
    except (TypeError, ValueError):
        return 2
    return max(1, min(6, level))


_BULLET_CHARS = "•●○◦▪▫■□◆◇·‣⁃※→"
_ROMAN_VALUES = {'i': 1, 'v': 5, 'x': 10, 'l': 50, 'c': 100, 'd': 500, 'm': 1000}
_CN_DIGITS = {
    '零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
    '五': 5, '六': 6, '七': 7, '八': 8, '九': 9,
}
_CN_UNITS = {'十': 10, '百': 100, '千': 1000}
_CIRCLED = {
    **{chr(0x2460 + i): i + 1 for i in range(20)},
    **{chr(0x3251 + i): 21 + i for i in range(15)},
    **{chr(0x32B1 + i): 36 + i for i in range(15)},
}

_BULLET_RE = re.compile(r"^\s{0,8}(?P<marker>[•●○◦▪▫■□◆◇·‣⁃※→]|[-–—*](?=\s))\s*")
_NUMERIC_RE = re.compile(r"^\s{0,8}(?P<marker>\d{1,3}\s*[.)、．）])\s*(?!\d)")
_PAREN_RE = re.compile(
    r"^\s{0,8}(?P<marker>[（(]\s*(?:\d{1,3}|[A-Za-z]{1,4}|[一二三四五六七八九十百]+|"
    r"[ivxlcdm]{1,4})\s*[)）])\s*"
)
_ROMAN_RE = re.compile(r"^\s{0,8}(?P<marker>[ivxlcdm]{1,4}[.)])\s+")
_ALPHA_RE = re.compile(r"^\s{0,8}(?P<marker>[A-Za-z][.)])\s+")
_CN_RE = re.compile(r"^\s{0,8}(?P<marker>[一二三四五六七八九十百]+[、.．)）])\s*")
_CIRCLED_RE = re.compile(r"^\s{0,8}(?P<marker>[\u2460-\u2473\u3251-\u325f\u32b1-\u32bf])\s*")
_DEFAULT_ALT = {'figure': '插图', 'formula': '公式', 'table': '表格'}
_CAPTION_LABEL_RE = re.compile(
    r"^\s*(?P<label>Figure|Fig\.?|Table|Tab\.?|Equation|Eq\.?|[图表式])\s*"
    r"(?P<num>[（(]?\s*(?:\d+(?:[.\-–—]\d+)*|[一二三四五六七八九十]+)\s*[)）]?)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class _MarkerInfo:
    ordered: bool
    style: str | None = None
    value: int | None = None


@dataclass(frozen=True, slots=True)
class _ListItem:
    marker: str
    content: str
    info: _MarkerInfo | None
    space: bool = False


def _roman_label(value):
    if value <= 0 or value >= 4000:
        return None
    pairs = (
        (1000, 'M'), (900, 'CM'), (500, 'D'), (400, 'CD'), (100, 'C'), (90, 'XC'),
        (50, 'L'), (40, 'XL'), (10, 'X'), (9, 'IX'), (5, 'V'), (4, 'IV'), (1, 'I'),
    )
    out = []
    for number, symbol in pairs:
        while value >= number:
            out.append(symbol)
            value -= number
    return ''.join(out)


def _roman_value(text):
    lower = text.lower()
    if not lower:
        return None
    total = 0
    previous = 0
    for char in reversed(lower):
        value = _ROMAN_VALUES.get(char)
        if value is None:
            return None
        if value < previous:
            total -= value
        else:
            total += value
            previous = value
    label = _roman_label(total)
    return total if label is not None and label.lower() == lower else None


def _alpha_label(value, upper):
    if value <= 0:
        return None
    chars = []
    while value > 0:
        value, remainder = divmod(value - 1, 26)
        chars.append(chr((65 if upper else 97) + remainder))
    return ''.join(reversed(chars))


def _chinese_value(text):
    total = 0
    current = 0
    for char in text:
        if char in _CN_DIGITS:
            current = _CN_DIGITS[char]
        elif char in _CN_UNITS:
            if current == 0:
                current = 1
            total += current * _CN_UNITS[char]
            current = 0
        else:
            return None
    return total + current


def _ordinal_token(token):
    """把括号/前缀中的序号词解析为 (可原生渲染的样式, 序号)。"""
    token = token.strip()
    if not token:
        return None, None
    if token.isdigit():
        value = int(token)
        return ('decimal' if value > 0 else None), (value if value > 0 else None)
    if len(token) == 1:
        char = token
        if char in 'ivxlcdm':
            return 'lower-roman', _roman_value(char)
        if char.isascii() and char.isalpha():
            return ('upper-alpha' if char.isupper() else 'lower-alpha'), ord(char.lower()) - 96
    if all(char in _ROMAN_VALUES for char in token.lower()):
        value = _roman_value(token)
        if value is not None:
            return 'lower-roman', value
    value = _chinese_value(token)
    if value is not None:
        return None, value
    return None, None


def _parse_marker(raw):
    marker = str(raw).strip()
    if not marker:
        return None
    if marker[0] in _BULLET_CHARS or (len(marker) == 1 and marker in '-–—*'):
        return _MarkerInfo(False)
    match = re.fullmatch(r"(\d{1,3})\s*([.)、．）])", marker)
    if match:
        value = int(match.group(1))
        if value <= 0:
            return _MarkerInfo(True)
        return _MarkerInfo(True, 'decimal' if match.group(2) == '.' else None, value)
    match = re.fullmatch(r"[（(]\s*([^()（）]+?)\s*[)）]", marker)
    if match:
        _, value = _ordinal_token(match.group(1))
        return _MarkerInfo(True, None, value)
    match = re.fullmatch(r"([一二三四五六七八九十百]+)[、.．)）]", marker)
    if match:
        return _MarkerInfo(True, None, _chinese_value(match.group(1)))
    if len(marker) == 1 and marker in _CIRCLED:
        return _MarkerInfo(True, None, _CIRCLED[marker])
    match = re.fullmatch(r"([ivxlcdm]{1,4})([.)])", marker)
    if match:
        value = _roman_value(match.group(1))
        if value is None:
            return None
        style = 'lower-roman' if match.group(2) == '.' else None
        return _MarkerInfo(True, style, value)
    match = re.fullmatch(r"([A-Za-z])([.)])", marker)
    if match:
        char = match.group(1)
        style = ('upper-alpha' if char.isupper() else 'lower-alpha') if match.group(2) == '.' else None
        return _MarkerInfo(True, style, ord(char.lower()) - 96)
    return None


def _split_list_block(block):
    text = str(block.get('text', ''))
    raw_marker = block.get('marker')
    if raw_marker is not None and str(raw_marker).strip():
        marker = str(raw_marker).strip()
        stripped = text.lstrip()
        if stripped.startswith(marker):
            rest = stripped[len(marker):]
            content = rest.lstrip()
            space = bool(rest[:1].isspace())
        else:
            content = text
            space = False
        info = _parse_marker(marker) or _MarkerInfo(True)
        return _ListItem(marker, content, info, space)
    for regex in (_BULLET_RE, _NUMERIC_RE, _PAREN_RE, _ROMAN_RE, _ALPHA_RE, _CN_RE, _CIRCLED_RE):
        match = regex.match(text)
        if not match:
            continue
        marker = match.group('marker')
        info = _parse_marker(marker)
        if info is None:
            continue
        rest = text[match.end('marker'):]
        return _ListItem(marker, rest.lstrip(), info, bool(rest[:1].isspace()))
    return _ListItem('', text, None)


def _native_marker(marker, style, value):
    if style == 'decimal':
        label = str(value)
    elif style in ('lower-alpha', 'upper-alpha'):
        label = _alpha_label(value, style == 'upper-alpha')
    elif style in ('lower-roman', 'upper-roman'):
        label = _roman_label(value)
        if label is not None and style == 'lower-roman':
            label = label.lower()
    else:
        return False
    return label is not None and marker == label + '.'


def _list_group_key(block):
    """连续 list 块的分组键：项目符号、可原生渲染的序号样式或通用有序列表。"""
    item = _split_list_block(block)
    info = item.info
    if info is None:
        return None
    if not info.ordered:
        return 'ul'
    if (info.style is not None and info.value is not None
            and _native_marker(item.marker, info.style, info.value)):
        return f'ol:{info.style}'
    return 'ol:plain'


def _render_list(blocks, key):
    ordered = key != 'ul'
    items = [(_split_list_block(block), block) for block in blocks]
    if not ordered:
        lines = ['<ul>']
        for item, block in items:
            lines.append(f'<li>{_inline_parts(item.content, block.get("scripts"))}</li>')
        lines.append('</ul>')
        return '\n'.join(lines)
    style = key.partition(':')[2] if key.startswith('ol:') else None
    native = bool(items) and style not in (None, 'plain') and all(
        item.info is not None
        and item.info.ordered
        and item.info.style is not None
        and item.info.value is not None
        and _native_marker(item.marker, item.info.style, item.info.value)
        for item, _ in items
    ) and len({item.info.style for item, _ in items}) == 1
    if native:
        first = items[0][0].info.value
        attrs = ''
        if style != 'decimal':
            attrs += f' style="list-style-type: {style}"'
        if first != 1:
            attrs += f' start="{first}"'
        lines = [f'<ol{attrs}>']
        expected = first
        for item, block in items:
            value = item.info.value
            value_attr = f' value="{value}"' if value != expected else ''
            lines.append(f'<li{value_attr}>{_inline_parts(item.content, block.get("scripts"))}</li>')
            expected = value + 1
        lines.append('</ol>')
        return '\n'.join(lines)
    values = [item.info.value if item.info is not None else None for item, _ in items]
    known = all(value is not None for value in values)
    attrs = ''
    if known and values[0] != 1:
        attrs += f' start="{values[0]}"'
    lines = [f'<ol class="list-plain"{attrs}>']
    expected = values[0] if known else None
    for index, (item, block) in enumerate(items):
        marker = ''
        if item.marker:
            marker = f'<span class="list-marker">{escape(_clean(item.marker))}</span>'
            if item.space and item.content:
                marker += ' '
        value_attr = ''
        if known and values[index] != expected:
            value_attr = f' value="{values[index]}"'
        lines.append(
            f'<li{value_attr}>{marker}{_inline_parts(item.content, block.get("scripts"))}</li>'
        )
        if known:
            expected = values[index] + 1
    lines.append('</ol>')
    return '\n'.join(lines)


def _caption_kind(text):
    match = _CAPTION_LABEL_RE.match(_clean(text))
    if not match:
        return None
    label = match.group('label').lower().rstrip('.')
    if label in ('图', 'figure', 'fig'):
        return 'figure'
    if label in ('表', 'table', 'tab'):
        return 'table'
    return 'formula'


def _associate_captions(entries):
    """为图表块选图注：显式 caption 字段优先，其次相邻的 caption 块。"""
    captions = {}
    consumed = set()
    regions = [
        i for i, (_, _, block) in enumerate(entries)
        if block.get('kind') in ('figure', 'formula', 'table')
    ]
    for i in regions:
        value = entries[i][2].get('caption')
        if value is None or value == '':
            continue
        if isinstance(value, dict):
            captions[i] = {
                'block': {
                    'text': value.get('text', ''),
                    'scripts': value.get('scripts') or {},
                }
            }
            plain = _plain_text(captions[i]['block'])
        else:
            plain = _clean(value)
            captions[i] = {'text': plain}
        for neighbour in (i - 1, i + 1):
            if 0 <= neighbour < len(entries) and neighbour not in consumed:
                other = entries[neighbour][2]
                if (other.get('kind') == 'caption'
                        and re.sub(r'\s+', '', _plain_text(other)) == re.sub(r'\s+', '', plain)):
                    consumed.add(neighbour)
    for i in regions:
        if i in captions:
            continue
        neighbour = i + 1
        if neighbour >= len(entries) or neighbour in consumed:
            continue
        block = entries[neighbour][2]
        if block.get('kind') != 'caption':
            continue
        label_kind = _caption_kind(_plain_text(block))
        if label_kind is None or label_kind == entries[i][2].get('kind'):
            captions[i] = {'block': block}
            consumed.add(neighbour)
    for i in regions:
        if i in captions:
            continue
        neighbour = i - 1
        if neighbour < 0 or neighbour in consumed:
            continue
        block = entries[neighbour][2]
        if block.get('kind') != 'caption':
            continue
        if _caption_kind(_plain_text(block)) == entries[i][2].get('kind'):
            captions[i] = {'block': block}
            consumed.add(neighbour)
    return captions, consumed


def _flow_body(zf, manifest, pages, begin, end, labels, width):
    from .reflow import join_text

    entries = []
    for number in range(begin, end):
        for index, block in enumerate(pages[number - 1]['blocks']):
            entries.append((number, index, block))
    indexed_captions, indexed_consumed = _associate_captions(entries)
    captions = {
        (entries[i][0], entries[i][1]): caption
        for i, caption in indexed_captions.items()
    }
    consumed = {(entries[i][0], entries[i][1]) for i in indexed_consumed}
    seen_scripts: set[str] = set()
    headings: dict[int, list[tuple[str, str]]] = {}

    def register(block):
        _register_scripts(zf, manifest, block, seen_scripts)

    def caption_parts(caption):
        if 'block' in caption:
            block = caption['block']
            register(block)
            return _inline(block), _plain_text(block)
        text = caption.get('text', '')
        return escape(_clean(text)), _clean(text)

    def page_marker(number):
        return (f'<span id="page-{number:0{width}d}" epub:type="pagebreak" '
                f'role="doc-pagebreak" title={quoteattr(labels["page"].format(n=number))}></span>')

    def table_rows(block, marker=''):
        header_rows = block.get('grid', {}).get('header_rows', 0)
        for r, row in enumerate(block['rows']):
            tag = 'th' if r < header_rows else 'td'
            cells = []
            for cell in row:
                attrs = ''
                if isinstance(cell, dict):
                    for key in ('rowspan', 'colspan'):
                        try:
                            span = int(cell.get(key, 1))
                        except (TypeError, ValueError):
                            span = 1
                        if span > 1:
                            attrs += f' {key}="{span}"'
                    cell = cell.get('text', '')
                content = escape(_clean(cell)).replace('\n', '<br/>')
                cells.append(f'<{tag}{attrs}>{marker}{content}</{tag}>')
                marker = ''
            yield '<tr>' + ''.join(cells) + '</tr>'

    def render_region(block, number, index, caption):
        kind = block['kind']
        caption_html = caption_plain = None
        if caption is not None:
            caption_html, caption_plain = caption_parts(caption)
        if block.get('rows'):
            lines = ['<figure class="table">', '<div class="table-wrap"><table><tbody>']
            lines.extend(table_rows(block))
            for source_page, part in block.get('continuations', ()):
                lines.extend(table_rows(part, page_marker(source_page)))
            lines.append('</tbody></table></div>')
            if caption_html is not None:
                lines.append(f'<figcaption>{caption_html}</figcaption>')
            lines.append('</figure>')
            return '\n'.join(lines)
        image = block['image']
        ext = image.suffix.lower()
        mime = {'.png': 'image/png', '.jpg': 'image/jpeg'}.get(ext)
        if mime is None:
            raise ValueError('不支持的 EPUB 图片格式')
        stem = f'asset-{number}-{index}'
        href = f'images/{stem}{ext}'
        zf.write(image, 'OEBPS/' + href, compress_type=zipfile.ZIP_STORED)
        manifest.append(
            f'    <item id={quoteattr(stem)} href={quoteattr(href)} media-type="{mime}"/>'
        )
        if block.get('alt') is not None:
            alt = block.get('alt')
        elif caption_plain:
            alt = caption_plain
        else:
            alt = _DEFAULT_ALT[kind]
        try:
            ratio = float(block.get('ratio', 1))
        except (TypeError, ValueError):
            ratio = 1.0
        # 短公式不放大到整屏，长公式、图表按可用栏宽缩放。
        percent = min(100, max(28, round(ratio * 125))) if kind == 'formula' else 100
        lines = [
            f'<figure class="{kind}">',
        ]
        if kind == 'formula':
            math = _mathml_fragment(block.get('formula'), 'block', _clean(alt))
            if math:
                lines.append(f'  {math}')
        lines.extend([
            f'  <img src={quoteattr("../" + href)} style="width:{percent}%" '
            f'alt={quoteattr(_clean(alt))}/>',
        ])
        if caption_html is not None:
            lines.append(f'  <figcaption>{caption_html}</figcaption>')
        lines.append('</figure>')
        return '\n'.join(lines)

    def render_block(block, number, index, caption):
        kind = block.get('kind')
        if kind in ('figure', 'formula', 'table'):
            return render_region(block, number, index, caption)
        register(block)
        if kind == 'heading':
            level = _heading_level(block)
            heading_id = f'heading-{number}-{index}'
            return f'<h{level} id="{heading_id}" class="heading">{_inline(block)}</h{level}>'
        if kind == 'paragraph':
            return f'<p class="paragraph">{_inline(block)}</p>'
        if kind == 'caption':
            return f'<p class="caption">{_inline(block)}</p>'
        if kind == 'code':
            return f'<pre class="code">{_inline(block)}</pre>'
        if kind == 'quote':
            return f'<blockquote class="quote">{_inline(block)}</blockquote>'
        if kind == 'footnote':
            return (
                '<aside class="footnote" epub:type="footnote" role="doc-footnote">'
                f'{_inline(block)}</aside>'
            )
        raise ValueError('未知的 EPUB 版面类型')

    out = []
    previous = ''
    for number in range(begin, end):
        blocks = pages[number - 1]['blocks']
        marker = '' if pages[number - 1].get('continued_table') else page_marker(number)
        first = blocks[0] if blocks else None
        if (previous and first is not None and (number, 0) not in consumed
                and first.get('kind') == 'paragraph'
                and not first.get('new_paragraph')
                and not re.search(r'[。！？.!?：:][”’」』）)]*$', previous)
                and not re.match(r'\s*(第.{1,8}[章节]|Chapter\b)', first.get('text', ''), re.I)
                and out and out[-1].startswith('<p class="paragraph">')
                and out[-1].endswith('</p>')):
            # 页码定位标记放在段内，跨页续句不插入可见页码或强制换行。
            current_text = first.get('text', '')
            register(first)
            joined = join_text(previous, current_text)
            prefix = joined.removesuffix(current_text)
            left = out.pop().removesuffix('</p>')
            if previous.endswith(('-', '\u00ad')) and not prefix.rstrip().endswith(('-', '\u00ad')):
                left = left[:-1]
            gap = ' ' if prefix.endswith(' ') else ''
            out.append(left + gap + marker + _inline(first) + '</p>')
            previous = current_text
            start = 1
        else:
            out.append(marker)
            previous = ''
            start = 0
        index = start
        while index < len(blocks):
            key = (number, index)
            block = blocks[index]
            if key in consumed:
                previous = ''
                index += 1
                continue
            kind = block.get('kind')
            if kind == 'list':
                group = []
                group_key = None
                cursor = index
                while cursor < len(blocks) and (number, cursor) not in consumed:
                    candidate = blocks[cursor]
                    if candidate.get('kind') != 'list':
                        break
                    item_key = _list_group_key(candidate)
                    if item_key is None:
                        item_key = group_key if group_key is not None else 'ul'
                    if group_key is None:
                        group_key = item_key
                    elif item_key != group_key:
                        break
                    group.append(candidate)
                    cursor += 1
                if group:
                    for item in group:
                        register(item)
                    out.append(_render_list(group, group_key or 'ul'))
                    previous = ''
                    index = cursor
                    continue
            previous = block.get('text', '') if kind == 'paragraph' and not block.get('running_matter') else ''
            caption = captions.get(key)
            out.append(render_block(block, number, index, caption))
            if kind == 'heading':
                headings.setdefault(number, []).append(
                    (f'heading-{number}-{index}', _plain_text(block))
                )
            index += 1
    return '\n'.join(out), headings


def _write_package(
    zf: zipfile.ZipFile,
    *,
    title: str,
    author: str,
    language: str,
    labels: dict[str, str],
    pages: list[dict],
    toc: list[list],
    width: int,
) -> None:
    # OCF：mimetype 必须是 ZIP 的第一个条目，且不压缩、内容无换行。
    zf.writestr("mimetype", _MIMETYPE, compress_type=zipfile.ZIP_STORED)
    zf.writestr("META-INF/container.xml", _CONTAINER_XML)
    zf.writestr("OEBPS/styles/style.css", _STYLE_CSS)

    manifest: list[str] = [
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
        'properties="nav"/>',
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '    <item id="style" href="styles/style.css" media-type="text/css"/>',
    ]
    spine: list[str] = []

    n_pages = len(pages)
    targets = {}
    headings: dict[int, list[tuple[str, str]]] = {}
    structured = all('blocks' in page for page in pages)
    if structured:
        for begin, end in _sections(pages, toc):
            href = _page_href(begin, width)
            for n in range(begin, end):
                targets[n] = href if n == begin else f'{href}#page-{n:0{width}d}'
            body, page_headings = _flow_body(zf, manifest, pages, begin, end, labels, width)
            headings.update(page_headings)
            doc = _xhtml(title=title, lang=language, css_href='../styles/style.css', body=body, body_class='flow')
            zf.writestr('OEBPS/' + href, doc.encode('utf-8'))
            properties = ' properties="mathml"' if '<math' in body else ''
            manifest.append(
                f'    <item id="section-{begin}" href="{href}" '
                f'media-type="application/xhtml+xml"{properties}/>'
            )
            spine.append(f'    <itemref idref="section-{begin}"/>')
    for number, page in enumerate([] if structured else pages, 1):
        targets[number] = _page_href(number, width)
        raw_text = page.get("text") if isinstance(page, dict) else None
        text = "" if raw_text is None else _clean(raw_text)
        image = page.get("image") if isinstance(page, dict) else None
        image_path = Path(image) if image is not None and str(image) != "" else None
        image_href: str | None = None
        if image_path is not None:
            if not image_path.is_file():
                raise FileNotFoundError(f"EPUB 页面原图不存在：{image_path}")
            image_href = f"../images/{_image_name(number, width)}"

        body = _page_body(
            number, text=text, image_href=image_href, labels=labels, width=width
        )
        doc = _xhtml(
            title=labels["page"].format(n=number),
            lang=language,
            css_href="../styles/style.css",
            body=body,
        )
        # 逐页写入：这一页的 XHTML / 原图写出后即可释放，不累计整书内容。
        zf.writestr(f"OEBPS/{_page_href(number, width)}", doc.encode("utf-8"))

        stem = f"{number:0{width}d}"
        manifest.append(
            f'    <item id="page-{stem}" href={quoteattr(_page_href(number, width))}'
            ' media-type="application/xhtml+xml"/>'
        )
        spine.append(f'    <itemref idref="page-{stem}"/>')
        if image_path is not None:
            # JPEG 本身已压缩，原样存储；ZipFile.write 流式拷贝，不整张读入内存。
            zf.write(
                image_path,
                f"OEBPS/images/{_image_name(number, width)}",
                compress_type=zipfile.ZIP_STORED,
            )
            manifest.append(
                f'    <item id="img-{stem}" '
                f'href={quoteattr(f"images/{_image_name(number, width)}")}'
                ' media-type="image/jpeg"/>'
            )

    nodes = _build_toc(toc, n_pages=n_pages, width=width, labels=labels, targets=targets)
    _refine_toc_headings(nodes, headings)
    # 同一 UID 同时用于 OPF 的 dc:identifier 与 NCX 的 dtb:uid。
    identifier = f"urn:uuid:{uuid.uuid4()}"
    ncx_doc = _render_ncx(
        uid=identifier,
        title=title,
        author=author,
        language=language,
        roots=nodes,
    )
    zf.writestr("OEBPS/toc.ncx", ncx_doc.encode("utf-8"))

    nav_body = (
        '<nav epub:type="toc" id="toc">\n'
        f'  <h1>{escape(labels["contents"])}</h1>\n'
        f"  {_render_toc_list(nodes)}\n"
        "</nav>"
    )
    nav_doc = _xhtml(
        title=labels["contents"],
        lang=language,
        css_href="styles/style.css",
        body=nav_body,
        body_class="nav",
    )
    zf.writestr("OEBPS/nav.xhtml", nav_doc.encode("utf-8"))

    opf = _render_opf(
        identifier=identifier,
        title=title,
        author=author,
        language=language,
        modified=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        manifest=manifest,
        spine=spine,
    )
    zf.writestr(_OPF_PATH, opf.encode("utf-8"))


def write_epub(
    target: Path,
    *,
    title: str,
    author: str,
    pages: list[dict],
    toc: list[list],
    language: str = "und",
) -> None:
    """写出一个 EPUB 3 文件。

    ``pages`` 按物理页顺序；每项为 ``{'text': str, 'image': Path | None}``。
    ``image`` 若存在，应为整页 JPEG，按字节原样收入。``toc`` 采用 PyMuPDF 的
    ``[[level, title, page], ...]`` 格式（level 从 1 起，page 为 1-based 物理
    页）；越界页与非法条目跳过，无可用目录时回退到第一页。``language`` 为
    BCP 47 标签，非法或为空时回退 ``und``。导航同时写入 EPUB 3 的
    ``nav.xhtml`` 与旧阅读器兼容的 ``toc.ncx``，两者共用同一棵导航树。

    Web 转换提供 blocks，按阅读顺序输出并按章分包。兼容只提供 text/image 的调用方。
    先写同目录临时文件再原子替换目标；失败时清理临时文件。
    """
    target = Path(target)
    lang = _normalize_language(language)
    labels = _labels(lang)
    title_text = _clean(title or "").strip() or labels["untitled"]
    author_text = _clean(author or "").strip()

    # EPUB 3 的 spine 不能为空：空页列表时生成一个空白占位页。
    page_list: list[dict] = pages if pages else [{"text": "", "image": None}]
    n_pages = len(page_list)
    width = max(4, len(str(n_pages)))

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=".tmp-", suffix=".epub"
    )
    os.close(fd)
    try:
        with zipfile.ZipFile(
            tmp_name, "w", compression=zipfile.ZIP_DEFLATED
        ) as zf:
            _write_package(
                zf,
                title=title_text,
                author=author_text,
                language=lang,
                labels=labels,
                pages=page_list,
                toc=toc or [],
                width=width,
            )
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
