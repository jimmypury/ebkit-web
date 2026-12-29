"""几何与页级统计的领域模型（规格 2.2）。

纯数据 + 纯函数，不依赖任何第三方库（ARCH-02）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..enums import PageKind


@dataclass(frozen=True, slots=True)
class Rect:
    """轴对齐矩形，单位 pt。x0<=x1, y0<=y1 由构造时保证。"""

    x0: float
    y0: float
    x1: float
    y1: float

    @staticmethod
    def of(x0: float, y0: float, x1: float, y1: float) -> "Rect":
        return Rect(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def area(self) -> float:
        return max(0.0, self.width) * max(0.0, self.height)

    def clip_to(self, other: "Rect") -> "Rect":
        """裁剪到 other 内；无交集时返回零面积矩形。"""
        x0 = max(self.x0, other.x0)
        y0 = max(self.y0, other.y0)
        x1 = min(self.x1, other.x1)
        y1 = min(self.y1, other.y1)
        if x1 <= x0 or y1 <= y0:
            return Rect(0.0, 0.0, 0.0, 0.0)
        return Rect(x0, y0, x1, y1)

    def to_json(self) -> dict[str, float]:
        return {"x0": self.x0, "y0": self.y0, "x1": self.x1, "y1": self.y1}


@dataclass(frozen=True, slots=True)
class PageGeometry:
    """页面几何（规格 4.1 PdfHandle.page_geometry）。"""

    pdf_page: int  # 1-based（ARCH-06）
    media_box: Rect
    crop_box: Rect
    rotate: int  # 0/90/180/270
    display_width: float
    display_height: float

    def to_json(self) -> dict:
        return {
            "pdf_page": self.pdf_page,
            "media_box": self.media_box.to_json(),
            "crop_box": self.crop_box.to_json(),
            "rotate": self.rotate,
            "display_width": round(self.display_width, 3),
            "display_height": round(self.display_height, 3),
        }


@dataclass(frozen=True, slots=True)
class PageShapeStats:
    """单页形态统计——ALG-06 的输入。

    所有比例为 [0,1]；无法测量时为 None（不得写 0 冒充，G-03）。
    """

    pdf_page: int  # 1-based
    readable: bool
    text_chars: int | None = None
    text_area_ratio: float | None = None
    img_cover_ratio: float | None = None
    largest_image_cover_ratio: float | None = None
    full_page_image: bool | None = None
    garbled_ratio: float | None = None
    image_count: int | None = None
    largest_image_px: int | None = None
    largest_image_short_edge_px: int | None = None
    vector_draw_count: int | None = None
    page_area: float | None = None
    error: str | None = None

    def to_json(self) -> dict:
        def r(v: float | None, nd: int = 4) -> float | None:
            return None if v is None else round(v, nd)

        return {
            "pdf_page": self.pdf_page,
            "readable": self.readable,
            "text_chars": self.text_chars,
            "text_area_ratio": r(self.text_area_ratio),
            "img_cover_ratio": r(self.img_cover_ratio),
            "largest_image_cover_ratio": r(self.largest_image_cover_ratio),
            "full_page_image": self.full_page_image,
            "garbled_ratio": r(self.garbled_ratio),
            "image_count": self.image_count,
            "largest_image_px": self.largest_image_px,
            "largest_image_short_edge_px": self.largest_image_short_edge_px,
            "vector_draw_count": self.vector_draw_count,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class PageVerdict:
    """页级判定结果，含触发的规则 ID（ARCH-04：结论必须可解释）。"""

    pdf_page: int
    kind: PageKind
    rule_id: str
    stats: PageShapeStats

    def to_json(self) -> dict:
        return {"pdf_page": self.pdf_page, "kind": self.kind.value, "rule_id": self.rule_id}


@dataclass(frozen=True, slots=True)
class ShapeVerdict:
    """书级形态判定结果（ALG-06 输出）。"""

    book_type: str
    content_origin: str
    classification_confidence: float | None
    text_layer_status: str
    rule_id: str
    explanation: tuple[str, ...] = field(default_factory=tuple)
    kind_counts: dict[str, int] = field(default_factory=dict)
    kind_ratios: dict[str, float] = field(default_factory=dict)
    effective_samples: int = 0
    sampled_pages: tuple[int, ...] = field(default_factory=tuple)
    needs_review: bool = False
    flags: tuple[str, ...] = field(default_factory=tuple)
    kind_counts_all: dict[str, int] = field(default_factory=dict)
    excluded_cover_pages: tuple[int, ...] = field(default_factory=tuple)

    def to_json(self) -> dict:
        return {
            "book_type": self.book_type,
            "content_origin": self.content_origin,
            "classification_confidence": (
                None
                if self.classification_confidence is None
                else round(self.classification_confidence, 2)
            ),
            "text_layer_status": self.text_layer_status,
            "rule_id": self.rule_id,
            "explanation": list(self.explanation),
            "kind_counts": dict(sorted(self.kind_counts.items())),
            "kind_ratios": {k: round(v, 4) for k, v in sorted(self.kind_ratios.items())},
            "effective_samples": self.effective_samples,
            "sampled_pages": list(self.sampled_pages),
            "needs_review": self.needs_review,
            "flags": list(self.flags),
            "kind_counts_all": dict(sorted(self.kind_counts_all.items())),
            "excluded_cover_pages": list(self.excluded_cover_pages),
        }
