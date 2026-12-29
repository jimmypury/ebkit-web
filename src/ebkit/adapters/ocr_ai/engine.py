"""以视觉模型充当 OCR 引擎（实现 `ports.recognition.OcrEngine`）。

诚实边界（M-04）：视觉模型返回的文字坐标不可靠，因此
* `words` 为空、`has_bbox=False`、`confidence=None`、`raw_conf_scale=None`；
* 调用方（如页码区域定位，需求 8.2）必须据 `has_bbox` 拒绝使用本引擎，
  转用 Tesseract 或按裁剪区单独调用。

这样做的目的：不让「模型说得像坐标」的输出流进需要真实坐标的环节。
"""

from __future__ import annotations

from typing import Sequence

from ...core.models.recognition import (
    CallBudget,
    ImagePayload,
    OcrResult,
    RenderedPage,
    SelfCheck,
)
from ...infra.aiconfig import AiConfig
from ..ai_http.client import AiVisionModel


class AiOcrEngine:
    """`ocr_page` 任务的薄封装。"""

    def __init__(self, model: AiVisionModel, ai: AiConfig):
        self._model = model
        self._ai = ai
        self.name = f"ai:{model.provider.name}"

    def selfcheck(self) -> SelfCheck:
        check = self._model.selfcheck()
        return SelfCheck(
            name=self.name,
            available=check.available,
            missing=check.missing,
            error_code=check.error_code,
            detail={**check.detail, "provides_bbox": False, "engine_kind": "vision_model"},
        )

    def recognize(
        self,
        image: RenderedPage,
        languages: Sequence[str] = (),
        *,
        budget: CallBudget | None = None,
    ) -> OcrResult:
        payload = ImagePayload(
            pdf_page=image.pdf_page,
            data=image.data,
            media_type=f"image/{image.image_format}",
            label=f"page-{image.pdf_page:04d}",
        )
        result = self._model.infer("ocr_page", [payload], budget=budget)
        data = result.data
        text = data.get("text") or ""
        lines = tuple(x for x in (data.get("lines") or []) if isinstance(x, str))
        orientation = data.get("orientation_degrees")
        return OcrResult(
            pdf_page=image.pdf_page,
            text=text,
            words=(),  # 模型不提供可信坐标（M-04）
            lines=lines or tuple(text.splitlines()),
            engine=self.name,
            engine_version=None,
            model=result.model,
            languages=tuple(languages),
            raw_conf_scale=None,  # 无引擎级置信度，不得伪造
            orientation_degrees=orientation if isinstance(orientation, int) else None,
            has_bbox=False,
            usage=result.usage,
            cache_hit=result.cache_hit,
            evidence_ref=result.evidence_ref,
        )


def build_ai_ocr(ai: AiConfig, **kw) -> AiOcrEngine | None:
    """按 `routes.ocr_page` 构造；未配置返回 None（调用方降级到文本层/Tesseract）。"""
    provider = ai.provider_for("ocr_page")
    if provider is None:
        return None
    return AiOcrEngine(AiVisionModel(provider, ai, **kw), ai)


__all__ = ["AiOcrEngine", "build_ai_ocr"]
