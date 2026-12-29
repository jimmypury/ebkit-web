"""PyMuPDF 适配器（规格 4.1、11.1、11.2）。

三条硬约束：
1. 只读打开源文件；本模块不含任何以源路径为目标的写操作（ARCH-01、G-01）。
2. 页码转换集中在 `_to_lib` / `_from_lib`，禁止裸算术（规格 11.1、依据 R2）。
3. 解析失败必须转成 `readable=False` 的统计记录或带错误码的异常，绝不返回猜测值。
"""

from __future__ import annotations

import unicodedata
from pathlib import Path
from typing import Any

import fitz  # PyMuPDF

from ...core.errors import ErrorCode, EbkitError, PasswordRequired, UnreadableSource
from ...core.models.pdfstats import PageGeometry, PageShapeStats, Rect
from ...core.models.recognition import RenderedPage
from ...core.outline import OutlineItem
from ...core.classify.rects import coverage_ratio, union_area

# ---------------------------------------------------------------- 页码基数转换
# 依据 R2（PyMuPDF 文档）：
#   * Document.load_page(i) / Document[i]        → i 为 0-based
#   * get_toc(simple=False)[k][2]（主页码）      → 1-based
#   * get_toc(simple=False)[k][3]["page"]        → 0-based
# 交换层一律 1-based（ARCH-06）。


def _to_lib(page_1based: int) -> int:
    """1-based → 库内部 0-based。"""
    if page_1based < 1:
        raise ValueError(f"页码必须为 1-based 正整数，收到 {page_1based}")
    return page_1based - 1


def _from_lib(page_0based: int) -> int:
    """库内部 0-based → 1-based。"""
    if page_0based < 0:
        raise ValueError(f"库内部页索引不能为负，收到 {page_0based}")
    return page_0based + 1


def _from_lib_toc_page(page_1based_from_get_toc: int) -> int | None:
    """get_toc 的主页码已是 1-based；-1 表示无法解析目标。"""
    if page_1based_from_get_toc is None or page_1based_from_get_toc < 1:
        return None
    return page_1based_from_get_toc


# ---------------------------------------------------------------- 文本质量判定

#: 私用区（PUA）范围：字形轮廓化/自造码常落在此区间，属于不可用文本信号
_PUA_RANGES = ((0xE000, 0xF8FF), (0xF0000, 0xFFFFD), (0x100000, 0x10FFFD))


def _is_pua(ch: str) -> bool:
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in _PUA_RANGES)


def garbled_ratio(text: str) -> float | None:
    """不可映射字符占比：U+FFFD、私用区、Cc/Cn 类。

    没有任何可见字符时返回 None（无法判断，G-03）。
    """
    visible = [c for c in text if not c.isspace()]
    if not visible:
        return None
    bad = 0
    for c in visible:
        if c == "\ufffd" or _is_pua(c):
            bad += 1
            continue
        cat = unicodedata.category(c)
        if cat in ("Cc", "Cn", "Co", "Cs"):
            bad += 1
    return bad / len(visible)


def _rect_of(seq: Any) -> Rect:
    x0, y0, x1, y1 = float(seq[0]), float(seq[1]), float(seq[2]), float(seq[3])
    return Rect.of(x0, y0, x1, y1)


LINK_KIND_MAP = {
    0: "none",  # LINK_NONE
    1: "internal_page",  # LINK_GOTO
    2: "uri",  # LINK_URI
    3: "launch",  # LINK_LAUNCH
    4: "named",  # LINK_NAMED
    5: "launch",  # LINK_GOTOR（跳到外部文件，按外部处理）
}


class PyMuPdfHandle:
    """`ports.pdf.PdfHandle` 的 PyMuPDF 实现。"""

    def __init__(
        self,
        doc: "fitz.Document",
        path: Path,
        *,
        collect_vector_stats: bool = False,
        encrypted_at_open: bool | None = None,
        authenticated: bool = False,
        needs_pass_at_open: bool | None = None,
    ):
        self._doc = doc
        self._path = path
        self._collect_vector_stats = collect_vector_stats
        self._sig_info: dict[str, Any] | None = None
        # PyMuPDF 在 authenticate() 成功后会把 is_encrypted 置为 False，
        # 因此必须在打开时抓取原始加密状态，否则报告会失真。
        self._encrypted_at_open = (
            bool(doc.is_encrypted) if encrypted_at_open is None else encrypted_at_open
        )
        self._authenticated = authenticated
        # 关键：needs_pass 只能在 authenticate() 之前读取一次并缓存，见下方说明。
        self._needs_pass_at_open = (
            bool(doc.needs_pass) if needs_pass_at_open is None else needs_pass_at_open
        )

    # ------------------------------------------------------------ 基本属性
    @property
    def page_count(self) -> int:
        return int(self._doc.page_count)

    @property
    def is_encrypted(self) -> bool:
        """打开时的加密状态（认证成功后仍为 True，描述的是文件本身）。"""
        return self._encrypted_at_open

    @property
    def authenticated(self) -> bool:
        return self._authenticated

    @property
    def needs_pass_at_open(self) -> bool:
        return self._needs_pass_at_open

    @property
    def permissions(self) -> int | None:
        try:
            return int(self._doc.permissions)
        except Exception:
            return None

    @property
    def text_extraction_allowed(self) -> bool | None:
        """受保护 PDF 可能禁止提取文本；此时不能把「取不到文本」当作「没有文本」。"""
        perms = self.permissions
        if perms is None:
            return None
        copy_bit = getattr(fitz, "PDF_PERM_COPY", 16)
        if not self._encrypted_at_open:
            return True
        return bool(perms & copy_bit)

    @property
    def needs_password(self) -> bool:
        """仍处于锁定状态（未提供或未通过口令）时为 True。

        ⚠️ 不得读取 `self._doc.needs_pass`：MuPDF 的 `pdf_needs_password()` 会用空口令
        调用 `pdf_authenticate_password()`，从而把已认证文档的解密密钥重置掉。之后
        所有内容流解压失败（MuPDF: zlib error），全书被误判为空白页。因此这里只用
        打开时缓存的值。回归测试见 tests/integration/test_encrypted_store_regression.py。
        """
        return self._needs_pass_at_open and not self._authenticated

    @property
    def has_signature(self) -> bool | None:
        """有效签名状态：True=确认已签名；False=确认无签名域；None=有签名域但未能确认。

        单看 SigFlags 不够：一个空的签名表单域也会把 SigFlags 置为 1，而未签名的
        签名域不是数字签名。因此这里区分「签名域存在」与「确实已签名」。
        """
        info = self.signature_info()
        if info["is_signed"] is True:
            return True
        if info["has_signature_field"] is False:
            return False
        return None

    def signature_info(self) -> dict[str, Any]:
        """有界扫描签名域（首尾各 5 页），返回证据可见的判定结果。"""
        if self._sig_info is not None:
            return self._sig_info
        result: dict[str, Any] = {
            "has_signature_field": None,
            "is_signed": None,
            "sigflags": None,
            "checked_pages": [],
            "signed_pages": [],
        }
        try:
            flags = self._doc.get_sigflags()
        except Exception:
            self._sig_info = result
            return result
        result["sigflags"] = None if flags is None else int(flags)
        if flags is None or int(flags) < 1:
            result["has_signature_field"] = False
            result["is_signed"] = False
            self._sig_info = result
            return result

        result["has_signature_field"] = True
        n = self.page_count
        window = sorted(
            set(list(range(1, min(5, n) + 1)) + list(range(max(1, n - 4), n + 1)))
        )
        sig_widget_type = getattr(fitz, "PDF_WIDGET_TYPE_SIGNATURE", 7)
        for p in window:
            try:
                page = self._doc.load_page(_to_lib(p))
                widgets = list(page.widgets() or [])
            except Exception:
                continue
            result["checked_pages"].append(p)
            for w in widgets:
                if getattr(w, "field_type", None) == sig_widget_type:
                    if getattr(w, "is_signed", None):
                        result["signed_pages"].append(p)
        if result["signed_pages"]:
            result["is_signed"] = True
        # 未在窗口内找到已签名域 → 保持 None（未知），不写 False（G-03）
        self._sig_info = result
        return result

    @property
    def is_repaired(self) -> bool | None:
        try:
            return bool(self._doc.is_repaired)
        except Exception:
            return None

    def info_dict(self) -> dict[str, str | None]:
        try:
            meta = dict(self._doc.metadata or {})
        except Exception:
            return {}
        return {k: (v if v not in ("", None) else None) for k, v in meta.items()}

    # ------------------------------------------------------------ 页面几何
    def page_geometry(self, page: int) -> PageGeometry:
        pg = self._doc.load_page(_to_lib(page))
        rect = pg.rect
        return PageGeometry(
            pdf_page=page,
            media_box=_rect_of(pg.mediabox),
            crop_box=_rect_of(pg.cropbox),
            rotate=int(pg.rotation),
            display_width=float(rect.width),
            display_height=float(rect.height),
        )

    # ------------------------------------------------------------ 导航
    def outline_items(self) -> list[OutlineItem] | None:
        try:
            raw = self._doc.get_toc(simple=False)
        except Exception:
            return None
        items: list[OutlineItem] = []
        for entry in raw:
            try:
                level = int(entry[0])
                title = str(entry[1] or "")
                page_1based = _from_lib_toc_page(int(entry[2]))
                dest = entry[3] if len(entry) > 3 else None
                kind_num = None
                raw_target = None
                if isinstance(dest, dict):
                    kind_num = dest.get("kind")
                    raw_target = dest.get("uri") or dest.get("file") or dest.get("name")
                    # 交叉校验：dest["page"] 为 0-based（R2）
                    if page_1based is None and dest.get("page") is not None:
                        try:
                            page_1based = _from_lib(int(dest["page"]))
                        except (TypeError, ValueError):
                            page_1based = None
                target_kind = LINK_KIND_MAP.get(
                    int(kind_num) if kind_num is not None else -1, "unknown"
                )
                if target_kind == "internal_page" and page_1based is None:
                    target_kind = "unknown"
                items.append(
                    OutlineItem(
                        level=level,
                        title=title,
                        pdf_page=page_1based,
                        target_kind=target_kind,
                        raw_target=str(raw_target) if raw_target else None,
                    )
                )
            except Exception:
                items.append(
                    OutlineItem(level=1, title="", pdf_page=None, target_kind="unknown")
                )
        return items

    def has_page_toc_links(self, pages: list[int]) -> bool | None:
        """页面内目录链接检测（与 Outline 独立，需求 2.2）。"""
        checked = 0
        for p in pages:
            if p < 1 or p > self.page_count:
                continue
            try:
                links = self._doc.load_page(_to_lib(p)).get_links()
            except Exception:
                continue
            checked += 1
            for lk in links:
                if int(lk.get("kind", 0)) == 1:  # LINK_GOTO
                    return True
        return False if checked else None

    # ------------------------------------------------------------ 页级统计
    def page_shape_stats(self, page: int) -> PageShapeStats:
        try:
            pg = self._doc.load_page(_to_lib(page))
        except Exception as exc:  # 单页损坏不影响整本（G-08）
            return PageShapeStats(
                pdf_page=page, readable=False, error=f"load_page_failed: {exc}"
            )

        if self.text_extraction_allowed is False:
            # G-03：权限受限时文本状态未知，不得记为 0/blank
            return PageShapeStats(
                pdf_page=page,
                readable=False,
                error="text_extraction_not_permitted",
            )

        try:
            rect = pg.rect
            # PyMuPDF 的 page.rect 已把 CropBox 归一化到原点 (0,0)，且文本/图像
            # bbox 与之同坐标系，可直接作为页面矩形使用。
            page_rect = _rect_of(rect)
            page_area = page_rect.area

            text_plain = pg.get_text("text") or ""
            text_chars = len(text_plain.strip())

            text_rects: list[Rect] = []
            image_rects: list[Rect] = []
            for blk in pg.get_text("blocks") or []:
                if len(blk) < 7:
                    continue
                btype = int(blk[6])
                r = _rect_of(blk)
                if btype == 0:
                    if str(blk[4] or "").strip():
                        text_rects.append(r)
                elif btype == 1:
                    image_rects.append(r)

            largest_px = 0
            largest_short_edge = 0
            info_rects: list[Rect] = []
            try:
                for info in pg.get_image_info() or []:
                    bbox = info.get("bbox")
                    if bbox:
                        info_rects.append(_rect_of(bbox))
                    w, h = int(info.get("width") or 0), int(info.get("height") or 0)
                    if w * h > largest_px:
                        largest_px = w * h
                        largest_short_edge = min(w, h)
            except Exception:
                pass

            # 合并两种来源（get_image_info 覆盖嵌套 XObject，blocks 覆盖渲染块）
            all_image_rects = info_rects + image_rects
            img_ratio = coverage_ratio(all_image_rects, page_rect)
            text_ratio = coverage_ratio(text_rects, page_rect)

            # 阈值判定属于领域层（规格 9.2）：适配器只报告可测量的比例，
            # `full_page_image` 保持 None，由 core.classify.is_full_page_image 决定。
            largest_cover = None
            if page_area > 0 and all_image_rects:
                largest_cover = max(
                    r.clip_to(page_rect).area / page_area for r in all_image_rects
                )

            vector_count = None
            if self._collect_vector_stats:
                try:
                    vector_count = len(pg.get_cdrawings() or [])
                except Exception:
                    vector_count = None

            return PageShapeStats(
                pdf_page=page,
                readable=True,
                text_chars=text_chars,
                text_area_ratio=text_ratio,
                img_cover_ratio=img_ratio,
                largest_image_cover_ratio=largest_cover,
                full_page_image=None,
                garbled_ratio=garbled_ratio(text_plain),
                image_count=len(all_image_rects),
                largest_image_px=largest_px or None,
                largest_image_short_edge_px=largest_short_edge or None,
                vector_draw_count=vector_count,
                page_area=page_area,
            )
        except Exception as exc:
            return PageShapeStats(
                pdf_page=page, readable=False, error=f"page_stats_failed: {exc}"
            )

    # ------------------------------------------------------------ 渲染（OCR 前置）
    def render(
        self,
        page: int,
        *,
        dpi: int = 200,
        clip: Rect | None = None,
        grayscale: bool = True,
        image_format: str = "png",
        max_pixels: int = 25_000_000,
        max_long_edge_px: int | None = None,
        jpeg_quality: int = 85,
    ) -> RenderedPage:
        """渲染一页为位图，只在内存中产生（ARCH-01：绝不写源目录）。

        两级尺寸约束（需求 13.2）：
        * `max_pixels`：总像素上限，超限按比例缩放并标 `downscaled`；
        * `max_long_edge_px`：长边上限，用于控制送模型的图片体积与成本。
        """
        pg = self._doc.load_page(_to_lib(page))
        base = pg.rect
        zoom = dpi / 72.0

        # 先按长边上限收敛 zoom，再按总像素上限收敛，避免先渲染大图再缩小
        long_edge_pt = max(base.width, base.height)
        if max_long_edge_px and long_edge_pt > 0:
            zoom = min(zoom, max_long_edge_px / long_edge_pt)
        if max_pixels and base.width > 0 and base.height > 0:
            est = (base.width * zoom) * (base.height * zoom)
            if est > max_pixels:
                zoom *= (max_pixels / est) ** 0.5
        downscaled = zoom < (dpi / 72.0) - 1e-9
        zoom = max(zoom, 0.05)

        colorspace = fitz.csGRAY if grayscale else fitz.csRGB
        pix = pg.get_pixmap(
            matrix=fitz.Matrix(zoom, zoom),
            colorspace=colorspace,
            clip=fitz.Rect(clip.x0, clip.y0, clip.x1, clip.y1) if clip else None,
            alpha=False,
        )
        fmt = image_format.lower()
        if fmt == "jpeg":
            data = pix.tobytes("jpeg", jpg_quality=jpeg_quality)
        else:
            fmt = "png"
            data = pix.tobytes("png")
        return RenderedPage(
            pdf_page=page,
            data=data,
            image_format=fmt,
            width_px=pix.width,
            height_px=pix.height,
            dpi=int(round(zoom * 72.0)),
            grayscale=grayscale,
            clip=clip,
            downscaled=downscaled,
        )

    def page_text(self, page: int, mode: str = "text") -> str:
        """读取页面已有文本层（零成本，用于「先本地后 AI」的降级链）。"""
        try:
            return self._doc.load_page(_to_lib(page)).get_text(mode) or ""
        except Exception:
            return ""

    # ------------------------------------------------------------ 生命周期
    def close(self) -> None:
        try:
            self._doc.close()
        except Exception:
            pass

    def __enter__(self) -> "PyMuPdfHandle":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.close()
        return False


class PyMuPdfReader:
    """`ports.pdf.PdfReader` 的 PyMuPDF 实现。"""

    name = "pymupdf"

    def __init__(self, *, collect_vector_stats: bool = False):
        self._collect_vector_stats = collect_vector_stats

    def open(self, path: Path, password: str | None = None) -> PyMuPdfHandle:
        p = Path(path)
        if not p.exists():
            raise UnreadableSource(f"文件不存在：{p}", detail={"path": str(p)})
        if not p.is_file():
            raise UnreadableSource(f"不是普通文件：{p}", detail={"path": str(p)})
        try:
            doc = fitz.open(p)  # 只读打开；绝不使用 incremental 保存（ARCH-01）
        except PermissionError as exc:
            raise EbkitError(
                ErrorCode.PERMISSION_DENIED, f"无权限读取：{p}", detail={"error": str(exc)}
            ) from exc
        except Exception as exc:  # fitz.FileDataError 等
            raise UnreadableSource(
                f"PDF 无法解析：{p}", detail={"error": f"{type(exc).__name__}: {exc}"}
            ) from exc

        # 只在此处读取一次 needs_pass / is_encrypted：
        # MuPDF 的 pdf_needs_password() 内部会以空口令重新认证，认证成功后再读取
        # 会破坏解密状态（详见 PyMuPdfHandle.needs_password 的说明）。
        needs_pass_at_open = bool(doc.needs_pass)
        encrypted_at_open = bool(doc.is_encrypted)
        authenticated = False
        if needs_pass_at_open and password:
            if not doc.authenticate(password):
                doc.close()
                raise PasswordRequired(f"密码不正确：{p}")
            authenticated = True
        # 无口令时仍返回句柄，供调用方报告加密状态并按需求 7.1 跳过
        return PyMuPdfHandle(
            doc,
            p,
            collect_vector_stats=self._collect_vector_stats,
            encrypted_at_open=encrypted_at_open,
            authenticated=authenticated,
            needs_pass_at_open=needs_pass_at_open,
        )

    def selfcheck(self) -> dict[str, object]:
        return {
            "adapter": self.name,
            "available": True,
            "pymupdf_version": getattr(fitz, "__version__", None),
            "mupdf_version": getattr(fitz, "mupdf_version", None),
        }


__all__ = [
    "PyMuPdfHandle",
    "PyMuPdfReader",
    "garbled_ratio",
    "union_area",
    "_to_lib",
    "_from_lib",
]
