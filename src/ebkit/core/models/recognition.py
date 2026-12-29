"""识别相关的领域模型（规格 4.3）。

纯数据结构，不依赖任何第三方库（ARCH-02）。三条贯穿性约束：

* 引擎/模型未提供的项必须为 `None`，不得用 0 或空串冒充（M-04、G-03）；
* 模型自报分数只存 `model_self_score`，不与 OCR 分数直接比较（9.1）；
* 抽取字段必须带证据引用，无证据的值不得采纳（G-02）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .pdfstats import Rect


@dataclass(frozen=True, slots=True)
class RenderedPage:
    """渲染出的页图（内存态；只允许落到输出/缓存目录，绝不写源目录 ARCH-01）。"""

    pdf_page: int  # 1-based
    data: bytes
    image_format: str  # png / jpeg
    width_px: int
    height_px: int
    dpi: int
    grayscale: bool
    clip: Rect | None = None  # 裁剪区（页面坐标，pt）；None 表示整页
    downscaled: bool = False  # 是否因像素上限被缩放（仅影响识别图，不影响成品）

    @property
    def pixels(self) -> int:
        return self.width_px * self.height_px

    def to_json(self) -> dict:
        return {
            "pdf_page": self.pdf_page,
            "image_format": self.image_format,
            "width_px": self.width_px,
            "height_px": self.height_px,
            "dpi": self.dpi,
            "grayscale": self.grayscale,
            "bytes": len(self.data),
            "clip": self.clip.to_json() if self.clip else None,
            "downscaled": self.downscaled,
        }


@dataclass(frozen=True, slots=True)
class ImagePayload:
    """要发给模型的图片。`media_type` 与 `data` 由 codec 编码成各协议格式。"""

    pdf_page: int
    data: bytes
    media_type: str  # image/png / image/jpeg
    label: str | None = None  # 提示词中引用该图的名字，如 "page-0004"


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """token 用量。按用户要求只统计数量，不计算金额（需求 13.2 亦禁止把估算当账单）。"""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None

    def merged(self, other: "TokenUsage") -> "TokenUsage":
        def add(a: int | None, b: int | None) -> int | None:
            if a is None and b is None:
                return None
            return (a or 0) + (b or 0)

        return TokenUsage(
            input_tokens=add(self.input_tokens, other.input_tokens),
            output_tokens=add(self.output_tokens, other.output_tokens),
            total_tokens=add(self.total_tokens, other.total_tokens),
            cached_input_tokens=add(self.cached_input_tokens, other.cached_input_tokens),
        )

    def to_json(self) -> dict:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cached_input_tokens": self.cached_input_tokens,
        }


@dataclass
class CallBudget:
    """调用预算（规格 13.2）。超限时抛 BudgetExceeded，不静默降级。"""

    max_calls: int | None = None
    max_tokens: int | None = None
    calls_used: int = 0
    tokens_used: int = 0
    cache_hits: int = 0

    def would_exceed_calls(self) -> bool:
        return self.max_calls is not None and self.calls_used >= self.max_calls

    def would_exceed_tokens(self) -> bool:
        return self.max_tokens is not None and self.tokens_used >= self.max_tokens

    def account(self, usage: TokenUsage) -> None:
        self.calls_used += 1
        self.tokens_used += usage.total_tokens or (
            (usage.input_tokens or 0) + (usage.output_tokens or 0)
        )

    def to_json(self) -> dict:
        return {
            "max_calls": self.max_calls,
            "max_tokens": self.max_tokens,
            "calls_used": self.calls_used,
            "tokens_used": self.tokens_used,
            "cache_hits": self.cache_hits,
        }


@dataclass(frozen=True, slots=True)
class OcrWord:
    text: str
    bbox: Rect | None  # 引擎不提供时为 None（M-04）
    confidence: float | None  # 引擎原始分数；无则 None，不得写 0


@dataclass(frozen=True, slots=True)
class OcrResult:
    """OCR 结果。`engine` 为 `tesseract` / `ai:<provider>` 等。"""

    pdf_page: int
    text: str
    words: tuple[OcrWord, ...] = field(default_factory=tuple)
    lines: tuple[str, ...] = field(default_factory=tuple)
    engine: str = "unknown"
    engine_version: str | None = None
    model: str | None = None
    languages: tuple[str, ...] = field(default_factory=tuple)
    raw_conf_scale: str | None = None  # 如 "0-100"；引擎未提供则 None
    orientation_degrees: int | None = None
    has_bbox: bool = False  # 明确声明是否提供了坐标（AI OCR 为 False）
    usage: TokenUsage | None = None
    cache_hit: bool = False
    evidence_ref: str | None = None  # ocr:<cache_key>

    def to_json(self) -> dict:
        return {
            "pdf_page": self.pdf_page,
            "text_chars": len(self.text),
            "engine": self.engine,
            "engine_version": self.engine_version,
            "model": self.model,
            "languages": list(self.languages),
            "raw_conf_scale": self.raw_conf_scale,
            "orientation_degrees": self.orientation_degrees,
            "has_bbox": self.has_bbox,
            "words": len(self.words),
            "usage": self.usage.to_json() if self.usage else None,
            "cache_hit": self.cache_hit,
            "evidence_ref": self.evidence_ref,
        }


@dataclass(frozen=True, slots=True)
class VisionResult:
    """结构化推理结果。`data` 已通过 JSON Schema 校验。"""

    task: str
    data: dict
    structured_mode: str  # native_json_schema / tool_call / prompt_fallback
    provider: str
    model: str | None
    prompt_version: str
    schema_version: str
    usage: TokenUsage = field(default_factory=TokenUsage)
    attempts: int = 1
    latency_ms: int = 0
    model_self_score: float | None = None  # 仅作信号，不与 OCR 分数比较（9.1）
    cache_hit: bool = False
    evidence_ref: str | None = None  # vis:<cache_key>
    raw_ref: str | None = None  # 原始响应缓存引用

    def to_json(self) -> dict:
        return {
            "task": self.task,
            "structured_mode": self.structured_mode,
            "provider": self.provider,
            "model": self.model,
            "prompt_version": self.prompt_version,
            "schema_version": self.schema_version,
            "usage": self.usage.to_json(),
            "attempts": self.attempts,
            "latency_ms": self.latency_ms,
            "model_self_score": self.model_self_score,
            "cache_hit": self.cache_hit,
            "evidence_ref": self.evidence_ref,
            "raw_ref": self.raw_ref,
        }


@dataclass(frozen=True, slots=True)
class SelfCheck:
    """适配器自检结果（`doctor` 命令消费）。"""

    name: str
    available: bool
    detail: dict = field(default_factory=dict)
    missing: tuple[str, ...] = field(default_factory=tuple)
    error_code: str | None = None

    def to_json(self) -> dict:
        return {
            "name": self.name,
            "available": self.available,
            "missing": list(self.missing),
            "error_code": self.error_code,
            **self.detail,
        }
