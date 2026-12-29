"""EPUB 3 生成器测试：包结构、链接、图文策略、nav/NCX 导航、转义与长书内存。"""

from __future__ import annotations

import posixpath
import re
import tracemalloc
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import fitz
import pytest

from ebkit.conversion.epub import write_epub

OPF_NS = "http://www.idpf.org/2007/opf"
DC_NS = "http://purl.org/dc/elements/1.1/"
XHTML_NS = "http://www.w3.org/1999/xhtml"
EPUB_NS = "http://www.idpf.org/2007/ops"
CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
XML_NS = "http://www.w3.org/XML/1998/namespace"
NCX_NS = "http://www.daisy.org/z3986/2005/ncx/"

OPF = f"{{{OPF_NS}}}"
DC = f"{{{DC_NS}}}"
XHTML = f"{{{XHTML_NS}}}"
EPUB = f"{{{EPUB_NS}}}"
NCX = f"{{{NCX_NS}}}"


def _jpeg(label: str) -> bytes:
    """伪造的 JPEG 字节流：生成器只做原样搬运，测试只需能按字节比对。"""
    return b"\xff\xd8\xff\xe0" + label.encode("utf-8") + bytes(range(256)) + b"\xff\xd9"


def _resolve(base: str, ref: str) -> str:
    """把 XHTML 中的相对引用解析成 ZIP 内路径（去掉片段）。"""
    target = ref.split("#", 1)[0]
    if not target:
        return base
    return posixpath.normpath(posixpath.join(posixpath.dirname(base), target))


def _read_opf(zf: zipfile.ZipFile) -> tuple[str, ET.Element]:
    container = ET.fromstring(zf.read("META-INF/container.xml"))
    assert container.tag == f"{{{CONTAINER_NS}}}container"
    rootfile = container.find(
        f"{{{CONTAINER_NS}}}rootfiles/{{{CONTAINER_NS}}}rootfile"
    )
    assert rootfile is not None
    assert rootfile.attrib["media-type"] == "application/oebps-package+xml"
    opf_path = rootfile.attrib["full-path"]
    assert opf_path in zf.namelist()
    return opf_path, ET.fromstring(zf.read(opf_path))


def _items(opf: ET.Element, opf_path: str) -> list[dict[str, str]]:
    manifest = opf.find(f"{OPF}manifest")
    assert manifest is not None
    items: list[dict[str, str]] = []
    for item in manifest.findall(f"{OPF}item"):
        href = item.attrib["href"]
        items.append(
            {
                "id": item.attrib["id"],
                "href": href,
                "media-type": item.attrib.get("media-type", ""),
                "properties": item.attrib.get("properties", ""),
                "path": posixpath.normpath(
                    posixpath.join(posixpath.dirname(opf_path), href)
                ),
            }
        )
    return items


def _spine_paths(opf: ET.Element, opf_path: str) -> list[str]:
    items = {item["id"]: item for item in _items(opf, opf_path)}
    spine = opf.find(f"{OPF}spine")
    assert spine is not None
    refs = spine.findall(f"{OPF}itemref")
    return [items[ref.attrib["idref"]]["path"] for ref in refs]


def _xhtml_refs(zf: zipfile.ZipFile, path: str) -> list[tuple[str, str]]:
    root = ET.fromstring(zf.read(path))
    refs: list[tuple[str, str]] = []
    for element in root.iter():
        for attr in ("href", "src"):
            value = element.attrib.get(attr)
            if value:
                refs.append((value, _resolve(path, value)))
    return refs


def _body_text(root: ET.Element) -> str:
    body = root.find(f"{XHTML}body")
    assert body is not None
    return "".join(body.itertext())


def _ncx_meta(root: ET.Element) -> dict[str, str]:
    head = root.find(f"{NCX}head")
    assert head is not None
    return {
        meta.attrib["name"]: meta.attrib.get("content", "")
        for meta in head.findall(f"{NCX}meta")
    }


def _nav_outline(root: ET.Element) -> list[tuple[int, str, str]]:
    """nav.xhtml 的 toc 导航：(层级, 标题, href) 深度优先序列。"""
    navs = [
        n for n in root.iter(f"{XHTML}nav") if n.attrib.get(f"{EPUB}type") == "toc"
    ]
    assert len(navs) == 1
    top = navs[0].find(f"{XHTML}ol")
    assert top is not None
    out: list[tuple[int, str, str]] = []

    def walk(ol: ET.Element, level: int) -> None:
        for li in ol.findall(f"{XHTML}li"):
            anchor = li.find(f"{XHTML}a")
            assert anchor is not None
            out.append((level, anchor.text or "", anchor.attrib["href"]))
            child = li.find(f"{XHTML}ol")
            if child is not None:
                walk(child, level + 1)

    walk(top, 1)
    return out


def _ncx_outline(root: ET.Element) -> list[tuple[int, str, str]]:
    """toc.ncx 的 navMap：(层级, 标题, src) 深度优先序列。"""
    nav_map = root.find(f"{NCX}navMap")
    assert nav_map is not None
    out: list[tuple[int, str, str]] = []

    def walk(parent: ET.Element, level: int) -> None:
        for point in parent.findall(f"{NCX}navPoint"):
            label = point.find(f"{NCX}navLabel/{NCX}text")
            content = point.find(f"{NCX}content")
            assert label is not None and content is not None
            out.append((level, label.text or "", content.attrib["src"]))
            walk(point, level + 1)

    walk(nav_map, 1)
    return out


@pytest.fixture()
def book(tmp_path: Path) -> tuple[Path, dict]:
    image1 = tmp_path / "scan-1.jpg"
    image1.write_bytes(_jpeg("first"))
    image2 = tmp_path / "scan-2.jpg"
    image2.write_bytes(_jpeg("second"))
    pages = [
        {"text": "Chapter 1 & <start>\nSecond line > end", "image": image1},
        {"text": "   \n  ", "image": image2},  # 纯图页
        {"text": '中文正文 & <测试>\n\n第二段 "引号"', "image": None},
        {"text": "", "image": None},  # 空白页
        {"text": "A page without an image, plain English text.", "image": None},
    ]
    toc = [
        [1, "第一章 & <开始>", 1],
        [2, "第一节", 2],
        [2, "第二节 > 续", 3],
        [1, 'Chapter 2 "Quoted"', 4],
        [1, "第五页", 5],
    ]
    target = tmp_path / "build" / "book.epub"
    result = write_epub(
        target,
        title='测试 & <书> "Quoted"',
        author="作者 & <A>",
        pages=pages,
        toc=toc,
        language="zh-CN",
    )
    assert result is None
    return target, {"pages": pages, "toc": toc, "img1": image1, "img2": image2}


def test_mimetype_is_first_and_uncompressed(book):
    target, _ = book
    with zipfile.ZipFile(target) as zf:
        infos = zf.infolist()
        names = [info.filename for info in infos]
        assert names[0] == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert infos[0].extra == b""
        assert zf.read("mimetype") == b"application/epub+zip"
        assert len(names) == len(set(names))
        for name in names:
            assert not name.startswith("/")
            assert "\\" not in name
            assert ".." not in name.split("/")
        assert zf.testzip() is None


def test_container_opf_manifest_and_spine_are_consistent(book):
    target, info = book
    with zipfile.ZipFile(target) as zf:
        names = set(zf.namelist())
        opf_path, opf = _read_opf(zf)
        assert opf_path == "OEBPS/content.opf"
        assert opf.tag == f"{OPF}package"
        assert opf.attrib["version"] == "3.0"
        metadata = opf.find(f"{OPF}metadata")
        assert metadata is not None
        unique_id = opf.attrib["unique-identifier"]
        identifiers = metadata.findall(f"{DC}identifier")
        assert [
            el.attrib.get("id")
            for el in identifiers
            if el.text and el.text.strip()
        ] == [unique_id]
        assert metadata.findtext(f"{DC}title") == '测试 & <书> "Quoted"'
        assert metadata.findtext(f"{DC}creator") == "作者 & <A>"
        assert metadata.findtext(f"{DC}language") == "zh-CN"
        modified = metadata.find(f"{OPF}meta[@property='dcterms:modified']")
        assert modified is not None
        assert re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", modified.text or ""
        )
        items = _items(opf, opf_path)
        ids = [item["id"] for item in items]
        assert len(ids) == len(set(ids))
        media_by_suffix = {
            ".xhtml": "application/xhtml+xml",
            ".css": "text/css",
            ".jpg": "image/jpeg",
            ".ncx": "application/x-dtbncx+xml",
        }
        for item in items:
            assert item["path"] in names, item
            suffix = posixpath.splitext(item["path"])[1]
            assert item["media-type"] == media_by_suffix[suffix]
        manifest_paths = {item["path"] for item in items}
        packaging = {"mimetype", "META-INF/container.xml", opf_path}
        assert names - packaging == manifest_paths
        nav_items = [item for item in items if "nav" in item["properties"].split()]
        assert len(nav_items) == 1
        assert nav_items[0]["media-type"] == "application/xhtml+xml"
        assert any(item["media-type"] == "text/css" for item in items)
        assert len([item for item in items if item["media-type"] == "image/jpeg"]) == 2
        by_id = {item["id"]: item for item in items}
        assert by_id["ncx"]["path"] == "OEBPS/toc.ncx"
        assert by_id["ncx"]["media-type"] == "application/x-dtbncx+xml"
        spine = opf.find(f"{OPF}spine")
        assert spine is not None
        assert spine.attrib.get("toc") == "ncx"
        spine_paths = _spine_paths(opf, opf_path)
        assert spine_paths == [
            f"OEBPS/text/page-{n:04d}.xhtml" for n in range(1, 6)
        ]
        assert len(spine_paths) == len(info["pages"])
        # 每个 XHTML 文档都是合法 XML，带标题、样式、语言属性
        for name in names:
            if not name.endswith(".xhtml"):
                continue
            root = ET.fromstring(zf.read(name))
            assert root.tag == f"{XHTML}html"
            assert root.attrib.get("lang") == "zh-CN"
            assert root.attrib.get(f"{{{XML_NS}}}lang") == "zh-CN"
            title = root.find(f"{XHTML}head/{XHTML}title")
            assert title is not None and (title.text or "").strip()
            links = root.findall(f"{XHTML}head/{XHTML}link")
            assert any(link.attrib.get("rel") == "stylesheet" for link in links)
        # EPUB 2 兼容 NCX：UID 与 OPF 一致、元数据完整、与 nav.xhtml 同一导航
        ncx_root = ET.fromstring(zf.read("OEBPS/toc.ncx"))
        assert ncx_root.tag == f"{NCX}ncx"
        assert ncx_root.attrib.get("version") == "2005-1"
        ncx_meta = _ncx_meta(ncx_root)
        identifier = identifiers[0].text or ""
        assert ncx_meta["dtb:uid"] == identifier
        assert ncx_meta["dtb:depth"] == "2"
        assert ncx_meta["dtb:totalPageCount"] == "0"
        assert ncx_meta["dtb:maxPageNumber"] == "0"
        assert (
            ncx_root.find(f"{NCX}docTitle/{NCX}text").text
            == '测试 & <书> "Quoted"'
        )
        assert ncx_root.find(f"{NCX}docAuthor/{NCX}text").text == "作者 & <A>"
        nav_root = ET.fromstring(zf.read("OEBPS/nav.xhtml"))
        expected_outline = [
            (1, "第一章 & <开始>", "text/page-0001.xhtml"),
            (2, "第一节", "text/page-0002.xhtml"),
            (2, "第二节 > 续", "text/page-0003.xhtml"),
            (1, 'Chapter 2 "Quoted"', "text/page-0004.xhtml"),
            (1, "第五页", "text/page-0005.xhtml"),
        ]
        assert _nav_outline(nav_root) == expected_outline
        assert _ncx_outline(ncx_root) == expected_outline
    # 含原图与特殊字符的整本书能被 PyMuPDF 打开，TOC 回读一致
    with fitz.open(target) as doc:
        assert doc.page_count == len(info["pages"])
        assert doc.get_toc() == info["toc"]


def test_links_resolve_and_page_images_are_embedded(book):
    target, info = book
    with zipfile.ZipFile(target) as zf:
        names = set(zf.namelist())
        opf_path, opf = _read_opf(zf)
        spine = _spine_paths(opf, opf_path)
        xhtml_names = sorted(n for n in names if n.endswith(".xhtml"))
        # 所有 href/src 都是可解析的相对引用，目标在 ZIP 中；带片段时片段存在
        for path in xhtml_names:
            for value, resolved in _xhtml_refs(zf, path):
                assert not value.startswith(
                    ("http://", "https://", "mailto:", "data:")
                ), value
                assert resolved in names, f"{path} 的 {value} 指向不存在的 {resolved}"
                fragment = value.partition("#")[2]
                if fragment:
                    target_root = ET.fromstring(zf.read(resolved))
                    assert any(
                        el.attrib.get("id") == fragment for el in target_root.iter()
                    )
        docs = [ET.fromstring(zf.read(path)) for path in spine]
        assert len(docs) == 5
        # 即使只提供旧式 text/image 参数，图片也必须在正文中可见。
        page1 = docs[0]
        imgs = list(page1.iter(f'{XHTML}img'))
        assert len(imgs) == 1
        image1_path = _resolve(spine[0], imgs[0].attrib['src'])
        assert zf.read(image1_path) == info["img1"].read_bytes()
        # 第 2 页：纯图页直接 img，没有可见正文，也没有重复的链接
        page2 = docs[1]
        imgs = list(page2.iter(f"{XHTML}img"))
        assert len(imgs) == 1
        image2_path = _resolve(spine[1], imgs[0].attrib["src"])
        assert zf.read(image2_path) == info["img2"].read_bytes()
        assert _body_text(page2).strip() == ""
        assert list(page2.iter(f"{XHTML}a")) == []
        # 第 3 页：纯文字，不引用图片
        page3 = docs[2]
        assert page3.find(f".//{XHTML}img") is None
        assert not [
            a
            for a in page3.iter(f"{XHTML}a")
            if a.attrib.get("href", "").endswith(".jpg")
        ]
        # 第 4 页：空白页仍在 spine 中
        assert docs[3].find(f".//{XHTML}img") is None
        # 第 5 页：纯文字英文
        assert "plain English text" in _body_text(docs[4])
        # 两张源图字节原样各出现一次，且都被某个 XHTML 引用
        image_paths = {n for n in names if n.lower().endswith(".jpg")}
        assert len(image_paths) == 2
        assert {zf.read(p) for p in image_paths} == {
            info["img1"].read_bytes(),
            info["img2"].read_bytes(),
        }
        referenced = set()
        for path in xhtml_names:
            for value, resolved in _xhtml_refs(zf, path):
                if value.endswith(".jpg"):
                    referenced.add(resolved)
        assert referenced == image_paths


def test_reflowable_text_wraps_freely_and_escapes_xml(book):
    target, _ = book
    with zipfile.ZipFile(target) as zf:
        raw1 = zf.read("OEBPS/text/page-0001.xhtml").decode("utf-8")
        assert "&amp;" in raw1 and "&lt;start&gt;" in raw1  # XML 特殊字符已转义
        assert "<script" not in raw1.lower()
        root1 = ET.fromstring(raw1)
        text1 = root1.find(f".//{XHTML}div[@class='page-text']")
        assert text1 is not None
        paras = text1.findall(f"{XHTML}p")
        assert len(paras) == 1
        assert (
            "".join(paras[0].itertext())
            == "Chapter 1 & <start>\nSecond line > end"
        )
        assert not list(root1.iter(f'{XHTML}br'))
        raw3 = zf.read("OEBPS/text/page-0003.xhtml").decode("utf-8")
        assert "中文正文" in raw3  # UTF-8 直写，不转成实体
        root3 = ET.fromstring(raw3)
        text3 = root3.find(f".//{XHTML}div[@class='page-text']")
        assert text3 is not None
        paras3 = text3.findall(f"{XHTML}p")
        assert ["".join(p.itertext()) for p in paras3] == [
            "中文正文 & <测试>",
            '第二段 "引号"',
        ]
        assert "第 3 页" in _body_text(root3)  # 页码提示，方便读者定位


def test_toc_is_nested_escaped_and_skips_bad_pages(tmp_path: Path):
    pages = [{"text": f"page {n}", "image": None} for n in range(1, 7)]
    toc = [
        [1, "第一章 & <开始>", 1],
        [2, "第一节", 2],
        [3, "第一小节", 2],
        [2, "第二节 > 续", 3],
        [1, '第二章 "引号"', 4],
        [4, "跳级", 5],
        [1, "越界页", 99],
        [2, "越界子项", 0],
        [3, "后续合法项", 6],
    ]
    target = tmp_path / "toc.epub"
    write_epub(target, title="T", author="A", pages=pages, toc=toc)
    with zipfile.ZipFile(target) as zf:
        nav = ET.fromstring(zf.read("OEBPS/nav.xhtml"))
        navs = [
            n
            for n in nav.iter(f"{XHTML}nav")
            if n.attrib.get(f"{EPUB}type") == "toc"
        ]
        assert len(navs) == 1
        assert navs[0].find(f"{XHTML}h1").text == "目录"
        top = navs[0].find(f"{XHTML}ol")
        assert top is not None
        top_items = top.findall(f"{XHTML}li")
        assert [li.find(f"{XHTML}a").text for li in top_items] == [
            "第一章 & <开始>",
            '第二章 "引号"',
        ]
        first_children = top_items[0].find(f"{XHTML}ol").findall(f"{XHTML}li")
        assert [li.find(f"{XHTML}a").text for li in first_children] == [
            "第一节",
            "第二节 > 续",
        ]
        assert [
            li.find(f"{XHTML}a").text
            for li in first_children[0].find(f"{XHTML}ol").findall(f"{XHTML}li")
        ] == ["第一小节"]
        second_children = top_items[1].find(f"{XHTML}ol").findall(f"{XHTML}li")
        assert [li.find(f"{XHTML}a").text for li in second_children] == [
            "跳级",
            "后续合法项",
        ]
        titles = [a.text for a in navs[0].iter(f"{XHTML}a")]
        assert "越界页" not in titles and "越界子项" not in titles
        for anchor in navs[0].iter(f"{XHTML}a"):
            assert (
                _resolve("OEBPS/nav.xhtml", anchor.attrib["href"])
                in zf.namelist()
            )
        opf_path, opf = _read_opf(zf)
        assert opf.find(f"{OPF}metadata/{DC}language").text == "und"
        # NCX 与 nav.xhtml 共享同一棵（归一化后的）导航树
        nav_root = ET.fromstring(zf.read("OEBPS/nav.xhtml"))
        ncx_root = ET.fromstring(zf.read("OEBPS/toc.ncx"))
        assert _ncx_outline(ncx_root) == _nav_outline(nav_root)
        normalized = [
            (1, "第一章 & <开始>", 1),
            (2, "第一节", 2),
            (3, "第一小节", 2),
            (2, "第二节 > 续", 3),
            (1, '第二章 "引号"', 4),
            (2, "跳级", 5),
            (2, "后续合法项", 6),
        ]
        assert _ncx_outline(ncx_root) == [
            (level, title, f"text/page-{page:04d}.xhtml")
            for level, title, page in normalized
        ]
        # PyMuPDF 回读 NCX：层级、标题、1-based 页号与归一化导航一致
        with fitz.open(target) as doc:
            assert doc.get_toc() == [
                [level, title, page] for level, title, page in normalized
            ]


def test_empty_toc_and_empty_author_fall_back_safely(tmp_path: Path):
    target = tmp_path / "no-toc.epub"
    write_epub(
        target,
        title="",
        author="",
        pages=[{"text": "hello", "image": None}],
        toc=[],
    )
    with zipfile.ZipFile(target) as zf:
        names = set(zf.namelist())
        opf_path, opf = _read_opf(zf)
        assert opf.findtext(f"{OPF}metadata/{DC}title") == "未命名"
        assert opf.find(f"{OPF}metadata/{DC}creator") is None
        assert opf.findtext(f"{OPF}metadata/{DC}language") == "und"
        nav = ET.fromstring(zf.read("OEBPS/nav.xhtml"))
        nav_el = [
            n
            for n in nav.iter(f"{XHTML}nav")
            if n.attrib.get(f"{EPUB}type") == "toc"
        ][0]
        items = nav_el.find(f"{XHTML}ol").findall(f"{XHTML}li")
        assert len(items) == 1
        anchor = items[0].find(f"{XHTML}a")
        assert anchor.text == "正文"
        assert (
            _resolve("OEBPS/nav.xhtml", anchor.attrib["href"])
            == "OEBPS/text/page-0001.xhtml"
        )
        assert "OEBPS/text/page-0001.xhtml" in names
        ncx_root = ET.fromstring(zf.read("OEBPS/toc.ncx"))
        assert _ncx_outline(ncx_root) == [(1, "正文", "text/page-0001.xhtml")]
        assert ncx_root.find(f"{NCX}docAuthor") is None
        with fitz.open(target) as doc:
            assert doc.get_toc() == [[1, "正文", 1]]


def test_empty_page_list_still_has_valid_spine(tmp_path: Path):
    target = tmp_path / "empty.epub"
    write_epub(target, title="Empty", author="", pages=[], toc=[])
    with zipfile.ZipFile(target) as zf:
        opf_path, opf = _read_opf(zf)
        refs = opf.find(f"{OPF}spine").findall(f"{OPF}itemref")
        assert len(refs) == 1
        for name in zf.namelist():
            if name.endswith((".xml", ".opf", ".xhtml", ".ncx")):
                ET.fromstring(zf.read(name))
        assert len([n for n in zf.namelist() if n.endswith(".xhtml")]) == 2
        assert "OEBPS/toc.ncx" in zf.namelist()


def test_language_drives_metadata_and_readable_labels(tmp_path: Path):
    target = tmp_path / "en.epub"
    write_epub(
        target,
        title="A Book",
        author="Alice",
        pages=[{"text": "Hello", "image": None}],
        toc=[[1, "One", 1]],
        language="en",
    )
    with zipfile.ZipFile(target) as zf:
        opf_path, opf = _read_opf(zf)
        assert opf.findtext(f"{OPF}metadata/{DC}language") == "en"
        nav = ET.fromstring(zf.read("OEBPS/nav.xhtml"))
        assert nav.find(f"{XHTML}body/{XHTML}nav/{XHTML}h1").text == "Contents"
        page = ET.fromstring(zf.read("OEBPS/text/page-0001.xhtml"))
        assert page.attrib.get("lang") == "en"
        assert page.attrib.get(f"{{{XML_NS}}}lang") == "en"
        assert "Page 1" in _body_text(page)
    # 非法语言标签回退 und，保证 OPF / xml:lang 合法
    invalid = tmp_path / "invalid-language.epub"
    write_epub(
        invalid,
        title="T",
        author="A",
        pages=[{"text": "x", "image": None}],
        toc=[],
        language="not a language!",
    )
    with zipfile.ZipFile(invalid) as zf:
        opf_path, opf = _read_opf(zf)
        assert opf.findtext(f"{OPF}metadata/{DC}language") == "und"


def test_ncx_and_nav_share_outline_and_pymupdf_reads_it(tmp_path: Path):
    pages = [{"text": f"page {n}", "image": None} for n in range(1, 7)]
    toc = [
        [1, "第一章 & <开始>", 1],
        [2, "第一节", 2],
        [2, "第二节", 3],
        [1, 'Chapter 2 "Quoted"', 4],
        [2, "Section 2.1", 5],
        [2, "Section 2.2", 6],
    ]
    target = tmp_path / "readback.epub"
    write_epub(
        target,
        title="回读书",
        author="作者",
        pages=pages,
        toc=toc,
        language="zh-CN",
    )
    with zipfile.ZipFile(target) as zf:
        opf_path, opf = _read_opf(zf)
        items = {item["id"]: item for item in _items(opf, opf_path)}
        assert items["ncx"]["path"] == "OEBPS/toc.ncx"
        spine = opf.find(f"{OPF}spine")
        assert spine is not None and spine.attrib.get("toc") == "ncx"
        ncx_root = ET.fromstring(zf.read("OEBPS/toc.ncx"))
        nav_root = ET.fromstring(zf.read("OEBPS/nav.xhtml"))
        outline = _ncx_outline(ncx_root)
        assert outline == _nav_outline(nav_root)
        expected_targets = [
            (1, "第一章 & <开始>", "OEBPS/text/page-0001.xhtml"),
            (2, "第一节", "OEBPS/text/page-0002.xhtml"),
            (2, "第二节", "OEBPS/text/page-0003.xhtml"),
            (1, 'Chapter 2 "Quoted"', "OEBPS/text/page-0004.xhtml"),
            (2, "Section 2.1", "OEBPS/text/page-0005.xhtml"),
            (2, "Section 2.2", "OEBPS/text/page-0006.xhtml"),
        ]
        assert [
            (level, title, _resolve("OEBPS/toc.ncx", src))
            for level, title, src in outline
        ] == expected_targets
        # navPoint 的 id / playOrder 按文档顺序连续，dtb:depth 等于实际层级
        points = list(ncx_root.iter(f"{NCX}navPoint"))
        assert [p.attrib["id"] for p in points] == [
            f"navPoint-{i}" for i in range(1, len(points) + 1)
        ]
        assert [p.attrib["playOrder"] for p in points] == [
            str(i) for i in range(1, len(points) + 1)
        ]
        assert _ncx_meta(ncx_root)["dtb:depth"] == "2"
    # 旧阅读器 / PyMuPDF 回读：TOC 层级、标题、1-based 页号完全一致
    with fitz.open(target) as doc:
        assert doc.page_count == len(pages)
        assert doc.get_toc() == toc


def test_invalid_xml_characters_are_removed(tmp_path: Path):
    target = tmp_path / "control.epub"
    write_epub(
        target,
        title="T\x00itle",
        author="A\x01uthor",
        pages=[{"text": "before\x00\x0b\x01after\x0csecond\nthird", "image": None}],
        toc=[[1, "T\x0boc & <x>", 1]],
        language="zh",
    )
    with zipfile.ZipFile(target) as zf:
        for name in zf.namelist():
            data = zf.read(name)
            if name.endswith((".xml", ".opf", ".xhtml", ".ncx")):
                assert b"\x00" not in data and b"\x0b" not in data
                ET.fromstring(data)  # 必须仍是合法 XML
        opf_path, opf = _read_opf(zf)
        assert opf.findtext(f"{OPF}metadata/{DC}title") == "Title"
        assert opf.findtext(f"{OPF}metadata/{DC}creator") == "Author"
        root = ET.fromstring(zf.read("OEBPS/text/page-0001.xhtml"))
        body = _body_text(root)
        assert "beforeafter" in body
        assert "second" in body and "third" in body
        nav = ET.fromstring(zf.read("OEBPS/nav.xhtml"))
        assert "Toc & <x>" in "".join(nav.itertext())
        ncx = ET.fromstring(zf.read("OEBPS/toc.ncx"))
        assert "Toc & <x>" in "".join(ncx.itertext())


def test_missing_image_fails_atomically(tmp_path: Path):
    target = tmp_path / "out" / "book.epub"
    target.parent.mkdir()
    target.write_bytes(b"previous")
    with pytest.raises(FileNotFoundError, match="页面原图"):
        write_epub(
            target,
            title="T",
            author="A",
            pages=[{"text": "x", "image": tmp_path / "missing.jpg"}],
            toc=[],
        )
    assert target.read_bytes() == b"previous"
    assert sorted(p.name for p in target.parent.iterdir()) == ["book.epub"]


def test_long_book_is_streamed_page_by_page(tmp_path: Path):
    n_pages = 120
    text = ("长书正文，用于检查逐页写入不会把所有页面同时留在内存。" * 1500)[:30_000]
    image = tmp_path / "scan.jpg"
    image.write_bytes(_jpeg("long") + b"\x00" * 250_000)
    pages = [
        {"text": text, "image": image if n % 4 == 0 else None}
        for n in range(1, n_pages + 1)
    ]
    target = tmp_path / "long.epub"
    tracemalloc.start()
    try:
        write_epub(
            target,
            title="长书",
            author="作者",
            pages=pages,
            toc=[[1, "正文", 1]],
            language="zh",
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # 全量保留 120 页 XHTML 约 10MB、30 张原图约 7.5MB；逐页写入峰值应远小于此。
    assert peak < 4 * 1024 * 1024, f"峰值 {peak / 1024 / 1024:.1f} MiB，疑似未逐页写入"
    with zipfile.ZipFile(target) as zf:
        names = zf.namelist()
        assert sum(n.startswith("OEBPS/text/") for n in names) == n_pages
        assert sum(n.startswith("OEBPS/images/") for n in names) == n_pages // 4
        assert "OEBPS/toc.ncx" in names
        opf_path, opf = _read_opf(zf)
        assert len(_spine_paths(opf, opf_path)) == n_pages
        last = ET.fromstring(zf.read(f"OEBPS/text/page-{n_pages:04d}.xhtml"))
        assert "长书正文" in _body_text(last)
