"""HTTP 传输层（规格 4.5、6.5「接口运行要求」、SEC-05/06）。

只用标准库 `urllib`：必需依赖仍然只有 PyMuPDF（规格 13.1）。

实现的运行要求：
* 超时、有限次重试、指数退避、`Retry-After`、每分钟请求上限（令牌桶）；
* 区分未配置凭据 / 鉴权失败 / 限流 / 超时 / 服务端错误 / 响应结构变化；
* 不得通过更换 IP 或并发绕过限流（单实例串行 + 全局节流）；
* 请求头与错误信息在落盘前脱敏（`Authorization` / `x-api-key` 只留长度）。
"""

from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from ...core.errors import AiError, ErrorCode
from ...infra.aiconfig import ProviderConfig
from .codecs import HttpRequest

#: 这些头在任何落盘/日志输出中都必须被替换
SENSITIVE_HEADERS = {"authorization", "x-api-key", "proxy-authorization", "cookie"}

#: 重试**当下**这次请求才有意义的错误。
#: 注意与 `ErrorCode.recoverable` 区分：鉴权失败对批次是「可恢复」的（改完 key 重跑即可），
#: 但立刻重试同一请求毫无意义，只会浪费配额。
RETRYABLE_CODES = {
    ErrorCode.AI_RATE_LIMITED,
    ErrorCode.AI_TIMEOUT,
    ErrorCode.AI_SERVER_ERROR,
    ErrorCode.AI_RESPONSE_INVALID,
}


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in headers.items():
        if k.lower() in SENSITIVE_HEADERS:
            out[k] = f"***({len(v)} chars)"
        else:
            out[k] = v
    return out


@dataclass
class RateLimiter:
    """每分钟请求上限的简单令牌桶（进程内串行调用即可满足 6.5）。"""

    max_per_minute: int | None
    _stamps: list[float] = field(default_factory=list)

    def acquire(self, *, sleep=time.sleep, now=time.monotonic) -> float:
        if not self.max_per_minute:
            return 0.0
        window = 60.0
        t = now()
        self._stamps = [s for s in self._stamps if t - s < window]
        waited = 0.0
        if len(self._stamps) >= self.max_per_minute:
            wait = window - (t - self._stamps[0]) + 0.01
            if wait > 0:
                sleep(wait)
                waited = wait
                t = now()
                self._stamps = [s for s in self._stamps if t - s < window]
        self._stamps.append(t)
        return waited


@dataclass(frozen=True, slots=True)
class HttpResult:
    status: int
    data: dict
    latency_ms: int
    attempts: int
    retry_after_waits: tuple[float, ...] = ()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # 不向重定向地址转发 Authorization 或页图。
        return None


class HttpTransport:
    """执行一次 codec 生成的请求，含重试与错误映射。"""

    def __init__(self, provider: ProviderConfig, *, opener=None, sleep=time.sleep):
        self.provider = provider
        self._sleep = sleep
        self._limiter = RateLimiter(provider.max_requests_per_minute)
        self._opener = opener or urllib.request.build_opener(
            _NoRedirect(), urllib.request.HTTPSHandler(context=ssl.create_default_context())
        )

    # ------------------------------------------------------------------ 执行
    def send(self, req: HttpRequest) -> HttpResult:
        provider = self.provider
        attempts = 0
        waits: list[float] = []
        last_error: AiError | None = None
        started = time.monotonic()

        while attempts <= provider.max_retries:
            attempts += 1
            self._limiter.acquire(sleep=self._sleep)
            try:
                status, payload = self._once(req)
                if status == 200:
                    return HttpResult(
                        status=status,
                        data=payload,
                        latency_ms=int((time.monotonic() - started) * 1000),
                        attempts=attempts,
                        retry_after_waits=tuple(waits),
                    )
                last_error = self._map_status(status, payload)
            except urllib.error.HTTPError as exc:  # 4xx/5xx
                body = self._read_error_body(exc)
                last_error = self._map_status(exc.code, body)
                if exc.code == 429:
                    ra = self._retry_after(exc)
                    if ra is not None:
                        waits.append(ra)
                        self._sleep(ra)
            except TimeoutError as exc:
                last_error = AiError(
                    ErrorCode.AI_TIMEOUT,
                    f"请求超时（{provider.timeout_seconds}s）：{exc}",
                    provider=provider.name,
                )
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", exc)
                code = (
                    ErrorCode.AI_TIMEOUT
                    if isinstance(reason, TimeoutError)
                    else ErrorCode.AI_SERVER_ERROR
                )
                last_error = AiError(
                    code, f"网络错误：{reason}", provider=provider.name
                )
            except json.JSONDecodeError as exc:
                last_error = AiError(
                    ErrorCode.AI_RESPONSE_INVALID,
                    f"响应不是合法 JSON：{exc}",
                    provider=provider.name,
                )

            if last_error is not None and last_error.code not in RETRYABLE_CODES:
                raise last_error  # 鉴权失败/端点错误：重试无意义，立即上报
            if attempts <= provider.max_retries:
                idx = min(attempts - 1, len(provider.backoff_seconds) - 1)
                delay = provider.backoff_seconds[idx] if provider.backoff_seconds else 1.0
                waits.append(delay)
                self._sleep(delay)

        assert last_error is not None
        raise last_error

    # ------------------------------------------------------------------ 内部
    def _once(self, req: HttpRequest) -> tuple[int, dict]:
        request = urllib.request.Request(
            req.url, data=req.body_bytes(), method="POST",
            headers={**req.headers, "accept": "application/json"},
        )
        with self._opener.open(request, timeout=self.provider.timeout_seconds) as resp:
            raw = resp.read()
            status = getattr(resp, "status", None) or resp.getcode()
        text = raw.decode("utf-8", errors="replace") if raw else ""
        if not text.strip():
            return status, {}
        return status, json.loads(text)

    @staticmethod
    def _read_error_body(exc: urllib.error.HTTPError) -> dict:
        try:
            raw = exc.read()
            return json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        except Exception:
            return {}

    @staticmethod
    def _retry_after(exc: urllib.error.HTTPError) -> float | None:
        value = exc.headers.get("Retry-After") if exc.headers else None
        if not value:
            return None
        try:
            return max(0.0, min(60.0, float(value)))
        except (TypeError, ValueError):
            return None

    def _map_status(self, status: int, payload: dict) -> AiError:
        msg = ""
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("type") or "")
            elif isinstance(err, str):
                msg = err
            msg = msg or str(payload.get("message") or "")
        key = self.provider.api_key()
        if key:
            msg = msg.replace(key, '[REDACTED]')
        detail = {"http_status": status}
        if status in (401, 403):
            return AiError(
                ErrorCode.AI_AUTH_FAILED,
                f"鉴权失败（HTTP {status}）：{msg}",
                provider=self.provider.name, status=status, detail=detail,
            )
        if status == 404:
            return AiError(
                ErrorCode.AI_UNCONFIGURED,
                f"端点或模型不存在（HTTP 404）：{msg}；请检查 api_url 与 model",
                provider=self.provider.name, status=status, detail=detail,
            )
        if status == 429:
            return AiError(
                ErrorCode.AI_RATE_LIMITED,
                f"被限流（HTTP 429）：{msg}",
                provider=self.provider.name, status=status, detail=detail,
            )
        if status in (408, 504):
            return AiError(
                ErrorCode.AI_TIMEOUT,
                f"上游超时（HTTP {status}）：{msg}",
                provider=self.provider.name, status=status, detail=detail,
            )
        if 400 <= status < 500:
            return AiError(
                ErrorCode.AI_RESPONSE_INVALID,
                f"请求被拒（HTTP {status}）：{msg}",
                provider=self.provider.name, status=status, detail=detail,
            )
        return AiError(
            ErrorCode.AI_SERVER_ERROR,
            f"服务端错误（HTTP {status}）：{msg}",
            provider=self.provider.name, status=status, detail=detail,
        )
