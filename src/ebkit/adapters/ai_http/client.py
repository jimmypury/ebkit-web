"""AI 视觉模型客户端：`ports.recognition.VisionModel` 的实现（规格 4.3）。

职责：
1. 按 codec 的降级链尝试结构化输出（native json_schema → tool_call → prompt_fallback），
   实际生效的方式写入 `structured_mode`，可审计（不允许「其实是自由文本」蒙混过关）；
2. 本地 JSON Schema 校验；违规按 `max_retries` 追加纠错提示重试，仍失败则拒绝采纳（M-05）；
3. 预算计量（调用数 + token 数；按用户要求不计算金额）；
4. 远程端点在 `allow_remote_images=false` 时直接拒绝（13.3）。
"""

from __future__ import annotations

import json
import re
import time
from typing import Sequence

from ...core.enums import StructuredMode
from ...core.errors import AiError, BudgetExceeded, ErrorCode
from ...core.models.recognition import (
    CallBudget,
    ImagePayload,
    SelfCheck,
    TokenUsage,
    VisionResult,
)
from ...infra.aiconfig import AiConfig, ProviderConfig
from .codecs import ProtocolError, codec_for
from .prompts import PROMPT_VERSION, prompt_for, system_for
from .schemas import SCHEMA_VERSION, SchemaViolation, schema_for, validate_json
from .transport import HttpTransport

_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


def extract_json_object(text: str) -> dict:
    """从模型文本里取出 JSON 对象。

    容忍三种常见形态：纯 JSON、被 ```json 包裹、前后带少量说明文字。
    容忍不等于放松校验——取出后仍要过 schema。
    """
    if not text or not text.strip():
        raise SchemaViolation(["模型返回空内容"])
    cleaned = _FENCE.sub("", text.strip())
    try:
        obj = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start < 0 or end <= start:
            raise SchemaViolation([f"返回内容不含 JSON 对象：{cleaned[:120]!r}"]) from None
        try:
            obj = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError as exc:
            raise SchemaViolation([f"JSON 解析失败：{exc}"]) from None
    if not isinstance(obj, dict):
        raise SchemaViolation([f"顶层必须是 JSON 对象，实际 {type(obj).__name__}"])
    return obj


class AiVisionModel:
    """一个 provider 对应一个实例。"""

    def __init__(
        self,
        provider: ProviderConfig,
        ai: AiConfig,
        *,
        transport: HttpTransport | None = None,
        sleep=time.sleep,
    ):
        self.provider = provider
        self.ai = ai
        self.name = f"ai:{provider.name}"
        self._codec = codec_for(provider.protocol) if provider.protocol else None
        self._transport = transport or HttpTransport(provider, sleep=sleep)

    # ------------------------------------------------------------------ 自检
    def selfcheck(self) -> SelfCheck:
        missing: list[str] = []
        if not self.provider.protocol:
            missing.append("protocol")
        if not self.provider.api_url:
            missing.append("api_url")
        if not self.provider.model:
            missing.append("model")
        if not self.provider.is_loopback and not self.provider.api_key():
            missing.append(f"env:{self.provider.api_key_env or '<未配置>'}")
        remote_blocked = not self.provider.is_loopback and not self.ai.allow_remote_images
        if remote_blocked:
            missing.append("allow_remote_images")
        return SelfCheck(
            name=self.name,
            available=not missing,
            missing=tuple(missing),
            error_code=ErrorCode.AI_UNCONFIGURED.code if missing else None,
            detail={
                "protocol": self.provider.protocol.value if self.provider.protocol else None,
                "api_url": self.provider.api_url,
                "model": self.provider.model,
                "is_loopback": self.provider.is_loopback,
                "structured_output": self.provider.structured_output.value,
                "prompt_version": self.provider.prompt_version,
                "schema_version": SCHEMA_VERSION,
            },
        )

    # ------------------------------------------------------------------ 推理
    def infer(
        self,
        task: str,
        images: Sequence[ImagePayload],
        *,
        schema: dict | None = None,
        prompt: str | None = None,
        system: str | None = None,
        budget: CallBudget | None = None,
        text_context: str | None = None,
    ) -> VisionResult:
        self._guard(images)
        schema = schema or schema_for(task)
        prompt = prompt or prompt_for(task)
        system = system if system is not None else system_for(task)
        codec = self._codec
        assert codec is not None  # _guard 已校验

        usage_total = TokenUsage()
        attempts = 0
        started = time.monotonic()
        violations: list[str] = []
        last_error: Exception | None = None

        for mode in codec.preferred_modes(self.provider):
            retry_hint = ""
            for _ in range(self.provider.max_retries + 1):
                if budget is not None:
                    if budget.would_exceed_calls():
                        raise BudgetExceeded(
                            f"调用数已达上限 {budget.max_calls}",
                            detail={"budget": budget.to_json(), "task": task},
                        )
                    if budget.would_exceed_tokens():
                        raise BudgetExceeded(
                            f"token 已达上限 {budget.max_tokens}",
                            detail={"budget": budget.to_json(), "task": task},
                        )
                attempts += 1
                request = codec.build(
                    self.provider,
                    task=task,
                    system=system,
                    prompt=prompt + retry_hint,
                    images=images,
                    schema=schema,
                    mode=mode,
                    text_context=text_context,
                )
                result = self._transport.send(request)
                parsed = codec.parse(result.data, mode)
                usage_total = usage_total.merged(parsed.usage)
                if budget is not None:
                    budget.account(parsed.usage)

                try:
                    payload = parsed.obj or extract_json_object(parsed.text or "")
                    validate_json(payload, schema)
                except SchemaViolation as exc:
                    violations = list(exc.errors)
                    last_error = exc
                    retry_hint = (
                        "\n\n【上一次输出不符合要求，请修正后重新输出完整 JSON】\n- "
                        + "\n- ".join(violations[:8])
                    )
                    continue

                if parsed.finish_reason in ("length", "max_tokens"):
                    violations = [f"输出被截断（finish_reason={parsed.finish_reason}）"]
                    last_error = SchemaViolation(violations)
                    retry_hint = "\n\n【上次输出被截断，请更简洁地只输出必需字段】"
                    continue

                return VisionResult(
                    task=task,
                    data=payload,
                    structured_mode=mode.value,
                    provider=self.provider.name,
                    model=parsed.model or self.provider.model,
                    prompt_version=self.provider.prompt_version or PROMPT_VERSION,
                    schema_version=SCHEMA_VERSION,
                    usage=usage_total,
                    attempts=attempts,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    model_self_score=_self_score(payload),
                )
            # 该模式重试用尽 → 尝试下一种结构化方式（降级）

        raise AiError(
            ErrorCode.AI_SCHEMA_VIOLATION,
            f"任务 {task} 的输出在 {attempts} 次尝试后仍不符合 schema：{violations[:4]}",
            provider=self.provider.name,
            detail={
                "task": task,
                "violations": violations,
                "attempts": attempts,
                "usage": usage_total.to_json(),
                "last_error": str(last_error) if last_error else None,
            },
        )

    # ------------------------------------------------------------------ 闸门
    def _guard(self, images: Sequence[ImagePayload]) -> None:
        if self._codec is None or not self.provider.api_url or not self.provider.model:
            raise AiError(
                ErrorCode.AI_UNCONFIGURED,
                f"provider {self.provider.name} 未完成配置（protocol/api_url/model）",
                provider=self.provider.name,
            )
        if images and not self.provider.is_loopback:
            if not self.ai.allow_remote_images:
                raise AiError(
                    ErrorCode.AI_REMOTE_IMAGES_DENIED,
                    "未开启 ai.allow_remote_images，拒绝向远程端点发送页图（需求 13.3）",
                    provider=self.provider.name,
                )
            if self.ai.offline:
                raise AiError(
                    ErrorCode.AI_UNCONFIGURED,
                    "--offline 模式禁止访问远程端点",
                    provider=self.provider.name,
                )


def _self_score(payload: dict) -> float | None:
    """模型自报分数仅作信号，单独保存，不与 OCR 分数比较（9.1）。"""
    value = payload.get("self_score")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def build_vision_model(ai: AiConfig, task: str, **kw) -> AiVisionModel | None:
    """按任务路由取 provider；未配置/未启用/离线时返回 None，由调用方降级。"""
    provider = ai.provider_for(task)
    if provider is None:
        return None
    return AiVisionModel(provider, ai, **kw)


__all__ = ["AiVisionModel", "build_vision_model", "extract_json_object", "ProtocolError"]
