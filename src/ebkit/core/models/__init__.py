"""领域数据模型。"""

from __future__ import annotations

from .pdfstats import (
    PageGeometry,
    PageShapeStats,
    PageVerdict,
    Rect,
    ShapeVerdict,
)
from .recognition import (
    CallBudget,
    ImagePayload,
    OcrResult,
    OcrWord,
    RenderedPage,
    SelfCheck,
    TokenUsage,
    VisionResult,
)

__all__ = [
    "CallBudget",
    "ImagePayload",
    "OcrResult",
    "OcrWord",
    "RenderedPage",
    "SelfCheck",
    "TokenUsage",
    "VisionResult",
    "PageGeometry",
    "PageShapeStats",
    "PageVerdict",
    "Rect",
    "ShapeVerdict",
]
