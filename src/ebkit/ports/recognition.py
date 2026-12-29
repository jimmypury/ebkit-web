"""OCR 与视觉模型端口（规格 4.3）。"""

from __future__ import annotations

from typing import Protocol, Sequence, runtime_checkable

from ..core.models.recognition import (
    CallBudget,
    ImagePayload,
    OcrResult,
    RenderedPage,
    SelfCheck,
    VisionResult,
)


@runtime_checkable
class OcrEngine(Protocol):
    """把页图转成文本。

    实现约束（M-04）：`OcrResult` 中引擎未提供的项必须为 `None`；
    不提供坐标的实现必须置 `has_bbox=False`，调用方据此拒绝用于页码区域定位。
    """

    name: str

    def selfcheck(self) -> SelfCheck:
        """分别检查 Python 包 / 外部引擎 / 语言包（需求 13.1）。"""

    def recognize(
        self,
        image: RenderedPage,
        languages: Sequence[str] = (),
        *,
        budget: CallBudget | None = None,
    ) -> OcrResult: ...


@runtime_checkable
class VisionModel(Protocol):
    """结构化多模态推理。

    实现约束（M-05、M-06、13.3）：
    1. 必须以 JSON Schema 约束输出，校验失败按 `max_retries` 重试后失败；
    2. 关键字段必须带证据引用，缺失即不可采纳；
    3. 允许多候选，禁止在证据不足时强行二选一；
    4. 自报分数写入 `model_self_score`，不参与与 OCR 分数的直接比较；
    5. `allow_remote_images=false` 时远程实现必须拒绝调用。
    """

    name: str

    def selfcheck(self) -> SelfCheck: ...

    def infer(
        self,
        task: str,
        images: Sequence[ImagePayload],
        *,
        schema: dict,
        prompt: str,
        system: str | None = None,
        budget: CallBudget | None = None,
        text_context: str | None = None,
    ) -> VisionResult: ...
