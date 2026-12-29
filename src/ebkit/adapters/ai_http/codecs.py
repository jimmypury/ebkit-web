"""三协议编解码（规格 4.3、用户指定的协议选项）。

统一职责边界：codec 只做「请求体/头的构造」与「响应 → (payload, usage)」的转换，
不含网络、重试、预算、缓存逻辑（那些在 transport / client 里）。

| 协议 | 路径 | 图片 | 结构化输出 | 用量字段 |
| --- | --- | --- | --- | --- |
| `openai_chat` | `{api_url}/chat/completions` | `image_url` + data URL | `response_format.json_schema` | `usage.prompt_tokens/completion_tokens` |
| `openai_responses` | `{api_url}/responses` | `input_image` + data URL | `text.format`(json_schema) | `usage.input_tokens/output_tokens` |
| `anthropic_messages` | `{api_url}/v1/messages` | `source.base64` | 无 schema 参数 → 工具调用强制 | `usage.input_tokens/output_tokens` |

`prompt_fallback` 模式对三者一致：不使用任何原生约束，把 schema 塞进提示词，
由 client 侧做本地校验并重试。实际使用的模式必须落盘（`structured_mode`），
避免「其实是自由文本」被当成强约束（可审计）。
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any, Sequence

from ...core.enums import AiProtocol, StructuredMode
from ...core.models.recognition import ImagePayload, TokenUsage
from ...infra.aiconfig import ProviderConfig

#: 结构化输出用的工具名（Anthropic 工具调用模式）
TOOL_NAME = "emit_result"


class ProtocolError(RuntimeError):
    """响应结构不符合协议约定（区别于 schema 校验失败）。"""


@dataclass(frozen=True, slots=True)
class HttpRequest:
    url: str
    headers: dict[str, str]
    body: dict

    def body_bytes(self) -> bytes:
        return json.dumps(self.body, ensure_ascii=False).encode("utf-8")


@dataclass(frozen=True, slots=True)
class ParsedResponse:
    text: str | None  # 文本形态的 JSON（native/prompt 模式）
    obj: dict | None  # 已是对象形态（工具调用模式）
    usage: TokenUsage
    finish_reason: str | None
    model: str | None

    def payload_text(self) -> str:
        if self.obj is not None:
            return json.dumps(self.obj, ensure_ascii=False)
        return self.text or ""


def _data_url(img: ImagePayload) -> str:
    return f"data:{img.media_type};base64,{base64.b64encode(img.data).decode('ascii')}"


def _strip_url(api_url: str) -> str:
    return api_url.rstrip("/")


def _schema_envelope(task: str, schema: dict) -> dict:
    """OpenAI 系列要求 schema 顶层为 object 且 additionalProperties:false。"""
    return {
        "name": f"{task}_result",
        "strict": True,
        "schema": schema,
    }


def _prompt_with_schema(prompt: str, schema: dict) -> str:
    return (
        prompt
        + "\n\n【输出格式】只输出一个 JSON 对象，不要包裹代码块，不要添加解释。"
        + "必须严格符合下面的 JSON Schema：\n"
        + json.dumps(schema, ensure_ascii=False, indent=2)
    )


class BaseCodec:
    protocol: AiProtocol
    native_modes: tuple[StructuredMode, ...] = ()

    def supports(self, mode: StructuredMode) -> bool:
        return mode is StructuredMode.PROMPT_FALLBACK or mode in self.native_modes

    def preferred_modes(self, provider: ProviderConfig) -> list[StructuredMode]:
        """降级链：显式指定则只用该模式；auto 时按 native → tool → prompt 依次尝试。"""
        if provider.structured_output is not StructuredMode.AUTO:
            return [provider.structured_output]
        chain = list(self.native_modes) + [StructuredMode.PROMPT_FALLBACK]
        seen: set[StructuredMode] = set()
        return [m for m in chain if not (m in seen or seen.add(m))]

    # ------------------------------------------------------------------ 接口
    def build(
        self,
        provider: ProviderConfig,
        *,
        task: str,
        system: str | None,
        prompt: str,
        images: Sequence[ImagePayload],
        schema: dict,
        mode: StructuredMode,
        text_context: str | None = None,
    ) -> HttpRequest:
        raise NotImplementedError

    def parse(self, data: dict, mode: StructuredMode) -> ParsedResponse:
        raise NotImplementedError

    # ------------------------------------------------------------------ 公共头
    def _base_headers(self, provider: ProviderConfig) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        headers.update({k: v for k, v in provider.custom_headers.items()})
        return headers


class OpenAiChatCodec(BaseCodec):
    protocol = AiProtocol.OPENAI_CHAT
    native_modes = (StructuredMode.NATIVE_JSON_SCHEMA, StructuredMode.TOOL_CALL)

    def build(self, provider, *, task, system, prompt, images, schema, mode, text_context=None):
        content: list[dict] = []
        user_text = prompt if mode is not StructuredMode.PROMPT_FALLBACK else _prompt_with_schema(prompt, schema)
        if text_context:
            user_text += (
                f"\n\n【已有文本层（机器 OCR 产物，可能存在错字/误认数字；"
                f"与图片不一致时以图片为准）】\n{text_context}"
            )
        content.append({"type": "text", "text": user_text})
        for img in images:
            content.append(
                {"type": "image_url", "image_url": {"url": _data_url(img), "detail": "high"}}
            )
        messages: list[dict] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": content})

        body: dict[str, Any] = {
            "model": provider.model,
            "messages": messages,
            "max_tokens": provider.max_output_tokens,
        }
        if provider.temperature is not None:
            body["temperature"] = provider.temperature
        if mode is StructuredMode.NATIVE_JSON_SCHEMA:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": _schema_envelope(task, schema),
            }
        elif mode is StructuredMode.TOOL_CALL:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": TOOL_NAME,
                        "description": "返回结构化结果",
                        "parameters": schema,
                    },
                }
            ]
            body["tool_choice"] = {"type": "function", "function": {"name": TOOL_NAME}}
        body.update(provider.extra_body or {})

        headers = self._base_headers(provider)
        key = provider.api_key()
        if key:
            headers["authorization"] = f"Bearer {key}"
        return HttpRequest(f"{_strip_url(provider.api_url)}/chat/completions", headers, body)

    def parse(self, data, mode):
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProtocolError(f"响应缺少 choices：{sorted(data)}")
        message = choices[0].get("message") or {}
        finish = choices[0].get("finish_reason")
        obj = None
        text = message.get("content")
        calls = message.get("tool_calls") or []
        if calls:
            args = (calls[0].get("function") or {}).get("arguments")
            if isinstance(args, str):
                try:
                    obj = json.loads(args)
                except json.JSONDecodeError as exc:
                    raise ProtocolError(f"tool_calls.arguments 不是合法 JSON：{exc}") from exc
            elif isinstance(args, dict):
                obj = args
        if isinstance(text, list):  # 少数网关返回分段内容
            text = "".join(part.get("text", "") for part in text if isinstance(part, dict))
        usage_raw = data.get("usage") or {}
        usage = TokenUsage(
            input_tokens=usage_raw.get("prompt_tokens"),
            output_tokens=usage_raw.get("completion_tokens"),
            total_tokens=usage_raw.get("total_tokens"),
            cached_input_tokens=(usage_raw.get("prompt_tokens_details") or {}).get("cached_tokens"),
        )
        return ParsedResponse(text=text, obj=obj, usage=usage, finish_reason=finish,
                              model=data.get("model"))


class OpenAiResponsesCodec(BaseCodec):
    protocol = AiProtocol.OPENAI_RESPONSES
    native_modes = (StructuredMode.NATIVE_JSON_SCHEMA,)

    def build(self, provider, *, task, system, prompt, images, schema, mode, text_context=None):
        user_text = prompt if mode is not StructuredMode.PROMPT_FALLBACK else _prompt_with_schema(prompt, schema)
        if text_context:
            user_text += (
                f"\n\n【已有文本层（机器 OCR 产物，可能存在错字/误认数字；"
                f"与图片不一致时以图片为准）】\n{text_context}"
            )
        content: list[dict] = [{"type": "input_text", "text": user_text}]
        for img in images:
            content.append({"type": "input_image", "image_url": _data_url(img), "detail": "high"})

        body: dict[str, Any] = {
            "model": provider.model,
            "input": [{"role": "user", "content": content}],
            "max_output_tokens": provider.max_output_tokens,
        }
        if system:
            body["instructions"] = system
        if provider.temperature is not None:
            body["temperature"] = provider.temperature
        if mode is StructuredMode.NATIVE_JSON_SCHEMA:
            env = _schema_envelope(task, schema)
            body["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": env["name"],
                    "strict": True,
                    "schema": env["schema"],
                }
            }
        body.update(provider.extra_body or {})

        headers = self._base_headers(provider)
        key = provider.api_key()
        if key:
            headers["authorization"] = f"Bearer {key}"
        return HttpRequest(f"{_strip_url(provider.api_url)}/responses", headers, body)

    def parse(self, data, mode):
        text: str | None = data.get("output_text")
        if not text:
            chunks: list[str] = []
            for item in data.get("output") or []:
                if not isinstance(item, dict):
                    continue
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                        chunks.append(part.get("text") or "")
            text = "".join(chunks) or None
        if text is None and "choices" in data:  # 兼容把 responses 映射到 chat 的网关
            return OpenAiChatCodec().parse(data, mode)
        usage_raw = data.get("usage") or {}
        usage = TokenUsage(
            input_tokens=usage_raw.get("input_tokens"),
            output_tokens=usage_raw.get("output_tokens"),
            total_tokens=usage_raw.get("total_tokens"),
            cached_input_tokens=(usage_raw.get("input_tokens_details") or {}).get("cached_tokens"),
        )
        return ParsedResponse(text=text, obj=None, usage=usage,
                              finish_reason=data.get("status"), model=data.get("model"))


class AnthropicMessagesCodec(BaseCodec):
    protocol = AiProtocol.ANTHROPIC_MESSAGES
    # Anthropic 没有 json_schema 参数：用工具调用强制结构（tool_choice 指定工具）
    native_modes = (StructuredMode.TOOL_CALL,)

    def build(self, provider, *, task, system, prompt, images, schema, mode, text_context=None):
        user_text = prompt if mode is not StructuredMode.PROMPT_FALLBACK else _prompt_with_schema(prompt, schema)
        if text_context:
            user_text += (
                f"\n\n【已有文本层（机器 OCR 产物，可能存在错字/误认数字；"
                f"与图片不一致时以图片为准）】\n{text_context}"
            )
        content: list[dict] = []
        for img in images:
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": img.media_type,
                        "data": base64.b64encode(img.data).decode("ascii"),
                    },
                }
            )
        content.append({"type": "text", "text": user_text})

        body: dict[str, Any] = {
            "model": provider.model,
            "max_tokens": provider.max_output_tokens,
            "messages": [{"role": "user", "content": content}],
        }
        if system:
            body["system"] = system
        if provider.temperature is not None:
            body["temperature"] = provider.temperature
        if mode is StructuredMode.TOOL_CALL:
            body["tools"] = [
                {
                    "name": TOOL_NAME,
                    "description": "返回结构化结果",
                    "input_schema": schema,
                }
            ]
            body["tool_choice"] = {"type": "tool", "name": TOOL_NAME}
        body.update(provider.extra_body or {})

        headers = self._base_headers(provider)
        headers["anthropic-version"] = provider.anthropic_version
        key = provider.api_key()
        if key:
            headers["x-api-key"] = key
        return HttpRequest(f"{_strip_url(provider.api_url)}/v1/messages", headers, body)

    def parse(self, data, mode):
        blocks = data.get("content")
        if not isinstance(blocks, list):
            raise ProtocolError(f"响应缺少 content 数组：{sorted(data)}")
        obj = None
        texts: list[str] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == TOOL_NAME:
                if isinstance(block.get("input"), dict):
                    obj = block["input"]
            elif block.get("type") == "text":
                texts.append(block.get("text") or "")
        usage_raw = data.get("usage") or {}
        usage = TokenUsage(
            input_tokens=usage_raw.get("input_tokens"),
            output_tokens=usage_raw.get("output_tokens"),
            total_tokens=None,
            cached_input_tokens=usage_raw.get("cache_read_input_tokens"),
        )
        return ParsedResponse(
            text="".join(texts) or None,
            obj=obj,
            usage=usage,
            finish_reason=data.get("stop_reason"),
            model=data.get("model"),
        )


CODECS: dict[AiProtocol, BaseCodec] = {
    AiProtocol.OPENAI_CHAT: OpenAiChatCodec(),
    AiProtocol.OPENAI_RESPONSES: OpenAiResponsesCodec(),
    AiProtocol.ANTHROPIC_MESSAGES: AnthropicMessagesCodec(),
}


def codec_for(protocol: AiProtocol) -> BaseCodec:
    codec = CODECS.get(protocol)
    if codec is None:  # pragma: no cover - 枚举已限制
        raise KeyError(f"未实现的协议：{protocol}")
    return codec
