"""网页转换工作台输入导入（``open_book``）的集成测试。

全部样本在 tmp_path 中即时生成，不读取真实书库、不依赖密钥。
"""

from __future__ import annotations

import io
import stat
import struct
import zipfile
import zlib
from pathlib import Path

import fitz
import pytest
pytest.importorskip('PIL')
from PIL import Image

from ebkit.conversion.ingest import InputError, open_book

RED = (255, 0, 0)


# ------------------------------------------------------------------ helpers


def _png(width: int = 20, height: int = 10, color: tuple[int, ...] = RED, mode: str = "RGB") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _jpeg(
    width: int = 20,
    height: int = 10,
    color: tuple[int, int, int] = (0, 255, 0),
    *,
    orientation: int | None = None,
) -> bytes:
    image = Image.new("RGB", (width, height), color)
    buffer = io.BytesIO()
    kwargs: dict = {}
    if orientation is not None:
        exif = Image.Exif()
        exif[0x0112] = orientation
        kwargs["exif"] = exif
    image.save(buffer, format="JPEG", **kwargs)
    return buffer.getvalue()


def _formatted(fmt: str, width: int = 20, height: int = 10, color: tuple[int, int, int] = (0, 0, 255)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format=fmt)
    return buffer.getvalue()


def _multi_frame(fmt: str) -> bytes:
    frames = [Image.new("RGB", (10, 10), (index * 80, 0, 0)) for index in range(3)]
    buffer = io.BytesIO()
    if fmt == "TIFF":
        frames[0].save(buffer, format="TIFF", save_all=True, append_images=frames[1:])
    else:
        frames[0].save(
            buffer,
            format=fmt,
            save_all=True,
            append_images=frames[1:],
            duration=100,
            loop=0,
        )
    return buffer.getvalue()


def _make_zip(path: Path, entries) -> Path:
    items = entries.items() if isinstance(entries, dict) else entries
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in items:
            archive.writestr(name, data)
    return path


def _make_pdf(path: Path, pages: int = 1) -> Path:
    doc = fitz.open()
    try:
        for _ in range(pages):
            doc.new_page(width=100, height=100)
        doc.save(str(path))
    finally:
        doc.close()
    return path


def _make_signed_pdf(path: Path, *, signed: bool = True, hidden: bool = False) -> Path:
    """手工构造带签名域的 PDF；``hidden`` 时控件不挂到页面上。"""
    doc = fitz.open()
    try:
        page = doc.new_page(width=300, height=300)
        sig = doc.get_new_xref()
        doc.update_object(
            sig,
            "<< /Type /Sig /Filter /Adobe.PPKLite "
            "/SubFilter /adbe.pkcs7.detached /Name (test) >>",
        )
        widget = doc.get_new_xref()
        value = f"/V {sig} 0 R" if signed else ""
        doc.update_object(
            widget,
            f"<< /Type /Annot /Subtype /Widget /FT /Sig /T (Sig1) "
            f"/Rect [10 10 100 50] /P {page.xref} 0 R {value} /F 4 >>",
        )
        if not hidden:
            doc.xref_set_key(page.xref, "Annots", f"[{widget} 0 R]")
        acroform = doc.get_new_xref()
        doc.update_object(acroform, f"<< /Fields [{widget} 0 R] /SigFlags 3 >>")
        doc.xref_set_key(doc.pdf_catalog(), "AcroForm", f"{acroform} 0 R")
        doc.save(str(path), garbage=0)
    finally:
        doc.close()
    return path


def _central_header_offsets(data: bytearray) -> list[int]:
    """按 EOCD 记录定位中央目录各条目的偏移（避免搜索压缩数据中的伪签名）。"""
    eocd = data.rfind(b"PK\x05\x06")
    assert eocd >= 0
    _sig, _d1, _d2, _n1, total, _size, cd_offset, _comment = struct.unpack_from(
        "<4s4H2LH", data, eocd
    )
    offsets: list[int] = []
    pos = cd_offset
    for _ in range(total):
        assert data[pos : pos + 4] == b"PK\x01\x02"
        offsets.append(pos)
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", data, pos + 28)
        pos += 46 + name_len + extra_len + comment_len
    return offsets


def _patch_central_uncompressed_size(path: Path, size: int) -> None:
    """伪造中央目录声明的展开大小，用于验证上限检查（不实际生成超大数据）。"""
    data = bytearray(path.read_bytes())
    for offset in _central_header_offsets(data):
        struct.pack_into("<I", data, offset + 24, size)
    path.write_bytes(data)


def _mark_zip_encrypted(path: Path) -> None:
    data = bytearray(path.read_bytes())
    for offset in _central_header_offsets(data):
        data[offset + 8] |= 0x01
        local_offset = struct.unpack_from("<I", data, offset + 42)[0]
        assert data[local_offset : local_offset + 4] == b"PK\x03\x04"
        data[local_offset + 6] |= 0x01
    path.write_bytes(data)


def _png_with_declared_size(width: int, height: int) -> bytes:
    """只含一行像素数据、但 IHDR 声明超大尺寸的 PNG。"""

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"\x00" + b"\x00" * (width * 3)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


# ------------------------------------------------------------------ errors


def test_input_error_is_value_error():
    assert issubclass(InputError, ValueError)


def test_unsupported_suffix_rejected(tmp_path):
    for name in ("notes.txt", "book.epub", "book"):
        path = tmp_path / name
        path.write_bytes(b"x")
        with pytest.raises(InputError, match="PDF 或 ZIP"):
            open_book(path)


def test_missing_file_rejected(tmp_path):
    with pytest.raises(InputError, match="不存在"):
        open_book(tmp_path / "missing.pdf")


def test_error_messages_do_not_leak_paths(tmp_path):
    secret_dir = tmp_path / "private-library-dir"
    secret_dir.mkdir()

    with pytest.raises(InputError) as excinfo:
        open_book(secret_dir / "private-book-name.pdf")
    assert "private-library-dir" not in str(excinfo.value)
    assert "private-book-name" not in str(excinfo.value)

    corrupt_pdf = secret_dir / "private-book-name.pdf"
    corrupt_pdf.write_bytes(b"%PDF-1.7\nbroken")
    with pytest.raises(InputError) as excinfo:
        open_book(corrupt_pdf)
    assert "private-library-dir" not in str(excinfo.value)
    assert "private-book-name" not in str(excinfo.value)

    corrupt_zip = _make_zip(
        secret_dir / "private-archive-name.zip",
        {"private-member-name.jpg": b"definitely not an image"},
    )
    with pytest.raises(InputError) as excinfo:
        open_book(corrupt_zip)
    message = str(excinfo.value)
    assert "private-library-dir" not in message
    assert "private-archive-name" not in message
    assert "private-member-name" not in message


# --------------------------------------------------------------------- PDF


def test_open_pdf_returns_readonly_document(tmp_path):
    path = _make_pdf(tmp_path / "book.pdf", pages=3)
    before = path.read_bytes()
    calls: list[tuple[int, int]] = []
    doc = open_book(path, lambda current, total: calls.append((current, total)))
    try:
        assert doc.is_pdf
        assert doc.page_count == 3
    finally:
        doc.close()
    assert calls == []
    assert path.read_bytes() == before


def test_open_pdf_accepts_uppercase_suffix(tmp_path):
    path = _make_pdf(tmp_path / "BOOK.PDF", pages=2)
    doc = open_book(path)
    try:
        assert doc.page_count == 2
    finally:
        doc.close()


def test_corrupt_pdf_rejected(tmp_path):
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.7\n" + b"\x00\x01broken-xref-and-objects\n" * 200)
    with pytest.raises(InputError, match="损坏|无法读取"):
        open_book(path)


@pytest.mark.parametrize(
    ("user_pw", "permissions", "pattern"),
    [
        ("secret", -4, "加密"),
        ("", -4, "加密"),
        ("", 0, "复制|修改"),
    ],
)
def test_encrypted_or_restricted_pdf_rejected(tmp_path, user_pw, permissions, pattern):
    path = tmp_path / "encrypted.pdf"
    doc = fitz.open()
    try:
        doc.new_page(width=100, height=100)
        doc.save(
            str(path),
            encryption=fitz.PDF_ENCRYPT_AES_256,
            owner_pw="owner-secret",
            user_pw=user_pw,
            permissions=permissions,
        )
    finally:
        doc.close()
    with pytest.raises(InputError, match=pattern):
        open_book(path)


def test_signed_pdf_rejected(tmp_path):
    path = _make_signed_pdf(tmp_path / "signed.pdf")
    with pytest.raises(InputError, match="签名"):
        open_book(path)


def test_signed_pdf_with_hidden_signature_field_rejected(tmp_path):
    path = _make_signed_pdf(tmp_path / "hidden-signed.pdf", hidden=True)
    with pytest.raises(InputError, match="签名"):
        open_book(path)


def test_unsigned_signature_field_is_not_treated_as_signed(tmp_path):
    path = _make_signed_pdf(tmp_path / "unsigned-field.pdf", signed=False)
    doc = open_book(path)
    try:
        assert doc.page_count == 1
    finally:
        doc.close()


def test_pdf_page_limit_boundary(tmp_path):
    allowed = _make_pdf(tmp_path / "allowed.pdf", pages=3000)
    doc = open_book(allowed)
    try:
        assert doc.page_count == 3000
    finally:
        doc.close()

    rejected = _make_pdf(tmp_path / "rejected.pdf", pages=3001)
    with pytest.raises(InputError, match="3000"):
        open_book(rejected)


# --------------------------------------------------------------------- ZIP


def test_zip_converts_supported_formats_in_natural_order(tmp_path):
    entries = [
        ("chapter10/1.jpg", _jpeg(50, 20)),
        ("chapter2/1.jpg", _jpeg(60, 20)),
        ("page1.webp", _formatted("WEBP", 21, 20)),
        ("page2.png", _png(20, 20)),
        ("page3.bmp", _formatted("BMP", 22, 20)),
        ("page4.tif", _formatted("TIFF", 23, 20)),
        ("page5.jpeg", _jpeg(24, 20)),
        ("page10.jpg", _jpeg(40, 20)),
        ("notes.txt", b"not an image"),
        ("Thumbs.db", b"\x00\x01\x02"),
    ]
    path = _make_zip(tmp_path / "book.zip", entries)
    before = path.read_bytes()
    calls: list[tuple[int, int]] = []
    doc = open_book(path, lambda current, total: calls.append((current, total)))
    try:
        assert doc.page_count == 8
        assert [round(page.rect.width) for page in doc] == [60, 50, 21, 20, 22, 23, 24, 40]
        assert calls == [(index, 8) for index in range(1, 9)]
    finally:
        doc.close()
    assert path.read_bytes() == before


def test_open_zip_accepts_uppercase_suffix(tmp_path):
    path = _make_zip(tmp_path / "IMAGES.ZIP", {"1.png": _png(11, 10)})
    doc = open_book(path)
    try:
        assert doc.page_count == 1
        assert round(doc[0].rect.width) == 11
    finally:
        doc.close()


def test_unsupported_page_is_not_silently_dropped(tmp_path):
    book = _make_zip(tmp_path / 'mixed.zip', {'1.jpg': _jpeg(), '2.heic': b'invalid'})
    with pytest.raises(InputError, match='heic'):
        open_book(book)


def test_zip_embeds_image_pixels(tmp_path):
    path = _make_zip(tmp_path / "red.zip", {"red.png": _png(20, 10, (255, 0, 0))})
    doc = open_book(path)
    try:
        pixmap = doc[0].get_pixmap()
        assert (pixmap.width, pixmap.height) == (20, 10)
        red, green, blue = pixmap.pixel(10, 5)
        assert red > 200 and green < 60 and blue < 60
    finally:
        doc.close()


def test_zip_applies_exif_orientation(tmp_path):
    path = _make_zip(
        tmp_path / "exif.zip",
        {"photo.jpg": _jpeg(40, 20, (255, 0, 0), orientation=6)},
    )
    doc = open_book(path)
    try:
        rect = doc[0].rect
        assert (round(rect.width), round(rect.height)) == (20, 40)
        red, green, blue = doc[0].get_pixmap().pixel(10, 20)
        assert red > 200 and green < 60 and blue < 60
    finally:
        doc.close()


def test_zip_skips_macosx_and_appledouble_entries(tmp_path):
    path = _make_zip(
        tmp_path / "mac.zip",
        [
            ("__MACOSX/._1.jpg", b"garbage"),
            ("__MACOSX/thumb.png", b"garbage"),
            ("folder/__MACOSX/1.jpg", b"garbage"),
            ("folder/._2.png", b"garbage"),
            ("._3.jpg", b"garbage"),
            ("1.png", _png(11, 10)),
            ("2.png", _png(12, 10)),
        ],
    )
    doc = open_book(path)
    try:
        assert doc.page_count == 2
        assert [round(page.rect.width) for page in doc] == [11, 12]
    finally:
        doc.close()


@pytest.mark.parametrize(
    "entries",
    [
        [],
        [("readme.txt", b"x")],
        [("__MACOSX/1.jpg", b"garbage")],
        [("._1.jpg", b"garbage")],
    ],
)
def test_zip_without_images_rejected(tmp_path, entries):
    path = _make_zip(tmp_path / "empty.zip", entries)
    with pytest.raises(InputError, match="没有|空"):
        open_book(path)


@pytest.mark.parametrize(
    "data",
    [
        b"definitely not an image",
        _png(50, 50)[:66],  # 截断的 PNG
        _jpeg(50, 50)[: len(_jpeg(50, 50)) // 2],  # 截断的 JPEG
    ],
)
def test_corrupt_image_rejected(tmp_path, data):
    path = _make_zip(tmp_path / "corrupt.zip", {"broken.jpg": data})
    with pytest.raises(InputError, match="损坏|无法识别"):
        open_book(path)


@pytest.mark.parametrize(
    ("name", "fmt"),
    [("multi.tif", "TIFF"), ("anim.webp", "WEBP"), ("anim.png", "PNG")],
)
def test_multiframe_images_rejected(tmp_path, name, fmt):
    path = _make_zip(tmp_path / "multi.zip", {name: _multi_frame(fmt)})
    with pytest.raises(InputError, match="多帧"):
        open_book(path)


def test_encrypted_zip_entry_rejected(tmp_path):
    path = _make_zip(tmp_path / "encrypted.zip", {"1.png": _png()})
    _mark_zip_encrypted(path)
    with pytest.raises(InputError, match="加密"):
        open_book(path)


def test_symlink_zip_entry_rejected(tmp_path):
    path = tmp_path / "symlink.zip"
    with zipfile.ZipFile(path, "w") as archive:
        link = zipfile.ZipInfo("link.png")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(link, "target")
        archive.writestr("ok.png", _png())
    with pytest.raises(InputError, match="符号链接"):
        open_book(path)


@pytest.mark.parametrize(
    "name",
    [
        "../evil.png",
        "/absolute.png",
        "dir/../../escape.png",
        "..\\evil.png",
        "C:/evil.png",
        "C:\\evil.png",
    ],
)
def test_path_traversal_entry_rejected(tmp_path, name):
    path = _make_zip(tmp_path / "traversal.zip", {name: _png()})
    with pytest.raises(InputError, match="路径"):
        open_book(path)


def test_zip_member_size_limit(tmp_path):
    path = _make_zip(tmp_path / "big-member.zip", {"1.png": _png()})
    _patch_central_uncompressed_size(path, 80 * 1024 * 1024 + 1)
    with pytest.raises(InputError, match="80 MiB"):
        open_book(path)


def test_zip_total_size_limit(tmp_path):
    entries = [(f"{index:02d}.png", _png(2, 2)) for index in range(26)]
    path = _make_zip(tmp_path / "big-total.zip", entries)
    # 26 * 80 MiB = 2080 MiB > 2 GiB，单个成员仍未超过 80 MiB
    _patch_central_uncompressed_size(path, 80 * 1024 * 1024)
    with pytest.raises(InputError, match="2 GiB"):
        open_book(path)


def test_zip_image_count_limit(tmp_path):
    entries = [(f"{index:04d}.png", _png(1, 1)) for index in range(3001)]
    path = _make_zip(tmp_path / "many.zip", entries)
    calls: list[tuple[int, int]] = []
    with pytest.raises(InputError, match="3000"):
        open_book(path, lambda current, total: calls.append((current, total)))
    assert calls == []


def test_zip_oversized_pixels_rejected(tmp_path):
    # 8000 * 5001 = 40,008,000 像素，超过 4000 万上限
    path = _make_zip(tmp_path / "huge.zip", {"huge.png": _png_with_declared_size(8000, 5001)})
    with pytest.raises(InputError, match="像素"):
        open_book(path)


def test_progress_called_once_per_image(tmp_path):
    path = _make_zip(tmp_path / "progress.zip", {"1.png": _png(), "2.png": _png()})
    calls: list[tuple[int, int]] = []
    doc = open_book(path, lambda current, total: calls.append((current, total)))
    try:
        assert doc.page_count == 2
    finally:
        doc.close()
    assert calls == [(1, 2), (2, 2)]


def test_progress_cancellation_propagates(tmp_path):
    class Cancelled(BaseException):
        pass

    path = _make_zip(
        tmp_path / "cancel.zip",
        [(f"{index}.png", _png()) for index in range(3)],
    )
    calls: list[tuple[int, int]] = []

    def progress(current: int, total: int) -> None:
        calls.append((current, total))
        if current == 2:
            raise Cancelled()

    with pytest.raises(Cancelled):
        open_book(path, progress)
    assert calls == [(1, 3), (2, 3)]


def test_progress_exception_cancellation_propagates(tmp_path):
    class CancelledError(Exception):
        pass

    path = _make_zip(tmp_path / "cancel2.zip", {"1.png": _png(), "2.png": _png()})

    def progress(current: int, total: int) -> None:
        raise CancelledError()

    with pytest.raises(CancelledError):
        open_book(path, progress)


def test_zip_does_not_extract_to_disk(tmp_path, monkeypatch):
    path = _make_zip(tmp_path / "book.zip", {"1.png": _png()})

    def fail(*_args, **_kwargs):
        raise AssertionError("不得解压到磁盘")

    monkeypatch.setattr(zipfile.ZipFile, "extract", fail)
    monkeypatch.setattr(zipfile.ZipFile, "extractall", fail)
    before = sorted(entry.name for entry in tmp_path.iterdir())
    doc = open_book(path)
    try:
        assert doc.page_count == 1
    finally:
        doc.close()
    assert sorted(entry.name for entry in tmp_path.iterdir()) == before


def test_invalid_zip_rejected(tmp_path):
    path = tmp_path / "bad.zip"
    path.write_text("not a zip file")
    with pytest.raises(InputError, match="压缩包已损坏"):
        open_book(path)
