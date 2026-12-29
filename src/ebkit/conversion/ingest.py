"""网页转换工作台的输入导入。

把 PDF 或 ZIP 图片包安全地打开为内存中的 PyMuPDF 文档：

- PDF 只读打开，拒绝加密、权限禁止复制/修改、已签名文档与损坏文件；
- ZIP 不解压到磁盘，按自然序逐张图片校验后写入内存 PDF；
- 所有输入问题以中文 :class:`InputError` 抛出，消息不包含路径。
"""

from __future__ import annotations

import io
import posixpath
import re
import stat
import warnings
import zipfile
from pathlib import Path
from typing import Any, Callable

import fitz
from PIL import Image, ImageOps, UnidentifiedImageError

__all__ = ["InputError", "open_book"]

#: 输出 PDF 的最大页数（PDF 页数与 ZIP 图片数共用）
_MAX_PAGES = 3000
#: 单张图片（解压前）的最大像素数
_MAX_IMAGE_PIXELS = 40_000_000
#: ZIP 单成员最大展开大小
_MAX_MEMBER_BYTES = 80 * 1024 * 1024
#: ZIP 全部成员最大展开大小
_MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
#: 读取 ZIP 成员时的分块大小
_READ_CHUNK = 1024 * 1024
#: 支持的图片扩展名（大小写不敏感）
_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
#: 支持的图片实际格式（由 Pillow 识别，不信任扩展名）
_SUPPORTED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP", "BMP", "TIFF"}
_EXIF_ORIENTATION = 0x0112
_UPRIGHT_ORIENTATIONS = frozenset({2, 3, 4, 5, 6, 7, 8})
_DIGITS_RE = re.compile(r"([0-9]+)")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_REF_RE = re.compile(r"(\d+)\s+\d+\s+R")

Progress = Callable[[int, int], Any]


class InputError(ValueError):
    """用户输入无法安全导入；消息为可直接展示的中文，不包含路径。"""


def open_book(path: Path, progress: Progress | None = None) -> fitz.Document:
    """打开待转换的 PDF 或 ZIP 图片包，返回内存中的 ``fitz.Document``。

    调用方负责 ``close()`` 返回的文档。``path`` 必须以 ``.pdf`` 或 ``.zip``
    结尾（大小写不敏感）。

    ZIP 内 JPG/JPEG、PNG、WEBP、BMP 与单帧 TIFF 图片按相对路径自然序排页，
    每张图片一页（1 像素 = 1 pt，EXIF 方向已纠正）。多帧图片会被拒绝，不会
    静默丢弃帧。若提供 ``progress``，则在开始转换每张图片前调用
    ``progress(current, total)``（``current`` 从 1 开始）；回调抛出的异常会
    原样向外传播，可用于取消转换。

    任何输入问题都会抛出 :class:`InputError`，消息不含文件或成员路径。
    """
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix not in (".pdf", ".zip"):
        raise InputError("仅支持 PDF 或 ZIP 文件")
    try:
        is_file = p.is_file()
    except OSError:
        is_file = False
    if not is_file:
        raise InputError("文件不存在或无法读取")
    if suffix == ".pdf":
        return _open_pdf(p)
    return _open_zip(p, progress)


# --------------------------------------------------------------------- PDF


def _discard(doc: fitz.Document) -> None:
    try:
        doc.close()
    except Exception:
        pass


def _pdf_is_encrypted(doc: fitz.Document) -> bool:
    """检测任何加密，包括空用户口令（打开后 is_encrypted 为 False）的 PDF。"""
    try:
        if doc.is_encrypted or doc.needs_pass:
            return True
    except Exception:
        return True
    try:
        kind, value = doc.xref_get_key(-1, "Encrypt")
    except Exception:
        return False
    return kind not in ("null", None, "") and value not in ("null", None, "")


def _pdf_permissions_restricted(doc: fitz.Document) -> bool:
    try:
        permissions = int(doc.permissions)
    except Exception:
        return True
    copy_bit = int(getattr(fitz, "PDF_PERM_COPY", 16))
    modify_bit = int(getattr(fitz, "PDF_PERM_MODIFY", 8))
    return not (permissions & copy_bit) or not (permissions & modify_bit)


def _xref_refs(value: str) -> list[int]:
    return [int(match) for match in _REF_RE.findall(value or "")]


def _field_is_signed(
    doc: fitz.Document,
    xref: int,
    inherited_ft: str | None = None,
    seen: set[int] | None = None,
) -> bool:
    """判断表单字段树中是否存在已填写的签名字段（/V 为签名值）。"""
    if seen is None:
        seen = set()
    if xref in seen:
        return False
    seen.add(xref)
    ft = inherited_ft
    try:
        kind, value = doc.xref_get_key(xref, "FT")
        if kind == "name" and value:
            ft = value.lstrip("/")
        if ft == "Sig":
            v_kind, v_value = doc.xref_get_key(xref, "V")
            if v_kind not in ("null", None, "") and v_value not in ("null", None, ""):
                return True
        kids_kind, kids_value = doc.xref_get_key(xref, "Kids")
        if kids_kind == "array":
            for child in _xref_refs(kids_value):
                if _field_is_signed(doc, child, ft, seen):
                    return True
    except Exception:
        return False
    return False


def _acroform_is_signed(doc: fitz.Document) -> bool:
    try:
        kind, value = doc.xref_get_key(doc.pdf_catalog(), "AcroForm")
    except Exception:
        return False
    if kind in ("null", None, ""):
        return False
    if kind == "xref":
        refs = _xref_refs(value)
        if not refs:
            return False
        try:
            fields_kind, fields_value = doc.xref_get_key(refs[0], "Fields")
        except Exception:
            return False
        if fields_kind != "array":
            return False
        for field in _xref_refs(fields_value):
            if _field_is_signed(doc, field):
                return True
        return False
    match = re.search(r"/Fields\s*\[(.*?)\]", value or "", re.S)
    if not match:
        return False
    for field in _xref_refs(match.group(1)):
        if _field_is_signed(doc, field):
            return True
    return False


def _pdf_is_signed(doc: fitz.Document) -> bool:
    """已签名 PDF 判定：认证签名（/Perms）或带签名值的签名字段。"""
    try:
        kind, _value = doc.xref_get_key(doc.pdf_catalog(), "Perms")
        if kind not in ("null", None, ""):
            return True
    except Exception:
        pass
    if _acroform_is_signed(doc):
        return True
    # 兜底：SigFlags 提示存在签名域时，逐页检查已签名的签名字段控件
    try:
        flags = int(doc.get_sigflags())
    except Exception:
        flags = 0
    if flags >= 1:
        sig_type = getattr(fitz, "PDF_WIDGET_TYPE_SIGNATURE", 7)
        for page in doc:
            try:
                widgets = page.widgets()
                if not widgets:
                    continue
                for widget in widgets:
                    if getattr(widget, "field_type", None) == sig_type and bool(
                        getattr(widget, "is_signed", False)
                    ):
                        return True
            except Exception:
                continue
    return False


def _open_pdf(path: Path) -> fitz.Document:
    try:
        doc = fitz.open(str(path), filetype="pdf")
    except Exception:
        raise InputError("PDF 文件已损坏或无法读取") from None
    try:
        if not doc.is_pdf:
            raise InputError("PDF 文件已损坏或无法读取")
        encrypted = _pdf_is_encrypted(doc)
        restricted = _pdf_permissions_restricted(doc)
        if encrypted and restricted:
            raise InputError("该 PDF 已加密或限制复制、修改，无法导入")
        if encrypted:
            raise InputError("不支持导入加密的 PDF")
        if restricted:
            raise InputError("该 PDF 限制复制或修改，无法导入")
        if _pdf_is_signed(doc):
            raise InputError("不支持导入已签名的 PDF")
        pages = int(doc.page_count)
        if pages > _MAX_PAGES:
            raise InputError(f"PDF 页数超过 {_MAX_PAGES} 页上限")
        if pages < 1:
            raise InputError("PDF 不包含任何页面，无法导入")
        return doc
    except InputError:
        _discard(doc)
        raise
    except Exception:
        _discard(doc)
        raise InputError("PDF 文件已损坏或无法读取") from None
    except BaseException:
        _discard(doc)
        raise


# --------------------------------------------------------------------- ZIP


def _normalized_name(info: zipfile.ZipInfo) -> str:
    return info.filename.replace("\\", "/")


def _is_directory(info: zipfile.ZipInfo) -> bool:
    return info.is_dir() or stat.S_ISDIR(info.external_attr >> 16)


def _check_member_name(name: str) -> None:
    if "\x00" in name:
        raise InputError("压缩包包含不安全的路径，已拒绝导入")
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or _DRIVE_RE.match(normalized):
        raise InputError("压缩包包含不安全的路径，已拒绝导入")
    if any(part == ".." for part in normalized.split("/")):
        raise InputError("压缩包包含不安全的路径，已拒绝导入")


def _validate_entries(infos: list[zipfile.ZipInfo]) -> None:
    """校验全部成员（含被忽略的非图片文件），并检查声明的展开大小。"""
    declared_total = 0
    for info in infos:
        _check_member_name(info.filename)
        if stat.S_ISLNK(info.external_attr >> 16):
            raise InputError("压缩包包含符号链接，已拒绝导入")
        if info.flag_bits & 0x1 or info.flag_bits & 0x40:
            raise InputError("不支持导入加密的压缩包")
        if _is_directory(info):
            continue
        size = int(info.file_size)
        if size > _MAX_MEMBER_BYTES:
            raise InputError("压缩包内单个文件超过 80 MiB 上限")
        declared_total += size
        if declared_total > _MAX_TOTAL_BYTES:
            raise InputError("压缩包解压后总大小超过 2 GiB 上限")


def _natural_key(name: str) -> tuple[tuple[int, int | str], ...]:
    parts = _DIGITS_RE.split(name.casefold())
    return tuple((0, int(part)) if part.isdigit() else (1, part) for part in parts if part)


def _is_metadata_entry(normalized: str) -> bool:
    parts = [part for part in normalized.split("/") if part]
    if not parts:
        return True
    if any(part.casefold() == "__macosx" for part in parts):
        return True
    return parts[-1].startswith("._")


def _select_images(infos: list[zipfile.ZipInfo]) -> list[zipfile.ZipInfo]:
    selected: list[tuple[str, zipfile.ZipInfo]] = []
    for info in infos:
        if _is_directory(info):
            continue
        name = _normalized_name(info)
        if _is_metadata_entry(name):
            continue
        extension = posixpath.splitext(name)[1].lower()
        if extension in {'.heic', '.heif', '.avif', '.gif', '.jp2', '.jxl', '.svg', '.pdf'}:
            raise InputError(f'压缩包包含不支持的 {extension} 页面，请先转成 JPEG 或 PNG，避免缺页')
        if extension not in _IMAGE_EXTENSIONS:
            continue
        selected.append((name, info))
    selected.sort(key=lambda item: _natural_key(item[0]))
    return [info for _name, info in selected]


def _read_member(
    archive: zipfile.ZipFile, info: zipfile.ZipInfo, read_total: int
) -> tuple[bytes, int]:
    """内存读取单个成员，并按实际展开字节数再次执行上限检查。"""
    buffer = bytearray()
    with archive.open(info, "r") as member:
        while True:
            chunk = member.read(_READ_CHUNK)
            if not chunk:
                break
            buffer.extend(chunk)
            if len(buffer) > _MAX_MEMBER_BYTES:
                raise InputError("压缩包内单个文件超过 80 MiB 上限")
            read_total += len(chunk)
            if read_total > _MAX_TOTAL_BYTES:
                raise InputError("压缩包解压后总大小超过 2 GiB 上限")
    return bytes(buffer), read_total


def _flatten_alpha(image: Image.Image) -> Image.Image:
    rgba = image if image.mode == "RGBA" else image.convert("RGBA")
    try:
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        try:
            background.paste(rgba, mask=rgba.getchannel("A"))
        except Exception:
            background.close()
            raise
        return background
    finally:
        if rgba is not image:
            rgba.close()


def _normalize_mode(image: Image.Image) -> tuple[Image.Image, bool]:
    """转换为 MuPDF 能可靠嵌入的 RGB/L；返回 (图像, 是否新建了图像)。"""
    mode = image.mode
    if mode in ("RGB", "L"):
        return image, False
    if mode == "P":
        if "transparency" in image.info:
            return _flatten_alpha(image), True
        return image.convert("RGB"), True
    if mode in ("RGBA", "LA", "PA", "RGBa", "La"):
        return _flatten_alpha(image), True
    if mode in ("1", "I", "I;16", "I;16B", "I;16L", "I;16N", "F"):
        return image.convert("L"), True
    return image.convert("RGB"), True


def _encode_image(image: Image.Image, source_format: str) -> bytes:
    buffer = io.BytesIO()
    if source_format == "JPEG":
        image.save(buffer, format="JPEG", quality=95)
    else:
        image.save(buffer, format="PNG")
    return buffer.getvalue()


def _append_image(doc: fitz.Document, data: bytes) -> None:
    """校验并转换单张图片为输出 PDF 的一页。"""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(data))
            try:
                _convert_and_append(doc, image, data)
            finally:
                image.close()
    except InputError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise InputError("图片像素超过 4000 万上限") from None
    except (
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        EOFError,
        ValueError,
        RuntimeError,
    ):
        raise InputError("压缩包内包含损坏或无法识别的图片") from None
    except Exception:
        raise InputError("压缩包内包含损坏或无法识别的图片") from None


def _convert_and_append(doc: fitz.Document, image: Image.Image, raw: bytes) -> None:
    image_format = (image.format or "").upper()
    if image_format not in _SUPPORTED_IMAGE_FORMATS:
        raise InputError("压缩包内包含不支持或已损坏的图片")
    try:
        frames = int(getattr(image, "n_frames", 1))
    except Exception:
        frames = 1
    if frames != 1:
        raise InputError("压缩包内包含多帧图片，无法完整转换")
    width, height = image.size
    if width <= 0 or height <= 0:
        raise InputError("压缩包内包含损坏的图片")
    if width * height > _MAX_IMAGE_PIXELS:
        raise InputError("图片像素超过 4000 万上限")
    try:
        orientation = int(image.getexif().get(_EXIF_ORIENTATION, 1))
    except Exception:
        orientation = 1
    if orientation not in _UPRIGHT_ORIENTATIONS:
        orientation = 1

    # 完整解码，截断或损坏的数据在这里暴露
    image.load()
    upright = ImageOps.exif_transpose(image) if orientation != 1 else image
    try:
        normalized, changed = _normalize_mode(upright)
        try:
            can_passthrough = (
                orientation == 1
                and not changed
                and image_format in ("JPEG", "PNG")
                and normalized.mode in ("RGB", "L")
            )
            stream = raw if can_passthrough else _encode_image(normalized, image_format)
            page_width, page_height = normalized.size
            page = doc.new_page(width=float(page_width), height=float(page_height))
            page.insert_image(
                fitz.Rect(0.0, 0.0, float(page_width), float(page_height)), stream=stream
            )
        finally:
            if normalized is not upright:
                normalized.close()
    finally:
        if upright is not image:
            upright.close()


def _open_zip(path: Path, progress: Progress | None) -> fitz.Document:
    try:
        archive = zipfile.ZipFile(path, "r")
    except Exception:
        raise InputError("压缩包已损坏或无法读取") from None
    out: fitz.Document | None = None
    try:
        try:
            infos = archive.infolist()
        except Exception:
            raise InputError("压缩包已损坏或无法读取") from None
        _validate_entries(infos)
        images = _select_images(infos)
        if not images:
            raise InputError("压缩包内没有可转换的图片")
        total = len(images)
        if total > _MAX_PAGES:
            raise InputError(f"图片数量超过 {_MAX_PAGES} 页上限")
        try:
            out = fitz.open()
        except Exception:
            raise InputError("无法创建 PDF 文档") from None
        read_total = 0
        for current, info in enumerate(images, 1):
            if progress is not None:
                # 回调异常（含取消）原样传播，不转换为 InputError
                progress(current, total)
            try:
                data, read_total = _read_member(archive, info, read_total)
            except InputError:
                raise
            except Exception:
                raise InputError("压缩包已损坏或无法读取") from None
            _append_image(out, data)
            del data
        if out.page_count != total:
            raise InputError("图片转换未完整完成，请检查压缩包")
        result = out
        out = None
        return result
    except BaseException:
        if out is not None:
            _discard(out)
        raise
    finally:
        try:
            archive.close()
        except Exception:
            pass
