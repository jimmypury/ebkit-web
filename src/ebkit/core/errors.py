"""错误码（规格 10.2 的子集：本次实现涉及的分类/IO 相关码）。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


@dataclass(frozen=True)
class ErrorSpec:
    code: str
    category: str
    recoverable: bool
    blocks_resource: bool
    blocks_batch: bool = False


class ErrorCode(Enum):
    PERMISSION_DENIED = ErrorSpec("permission_denied", "io", True, True)
    UNREADABLE_SOURCE = ErrorSpec("unreadable_source", "io", True, True)
    PARSE_ERROR = ErrorSpec("parse_error", "parse", True, False)
    ENCRYPTED = ErrorSpec("encrypted", "access", True, False)
    PASSWORD_REQUIRED = ErrorSpec("password_required", "access", True, True)
    UNSUPPORTED_FORMAT = ErrorSpec("unsupported_format", "classify", False, True)
    FORMAT_MISMATCH = ErrorSpec("format_mismatch", "classify", False, False)
    SOURCE_CHANGED = ErrorSpec("source_changed", "consistency", True, False)
    OUTPUT_CONFLICT = ErrorSpec("output_conflict", "storage", True, True)
    INTERRUPTED = ErrorSpec("interrupted", "control", True, False)
    CONFIG_INVALID = ErrorSpec("config_invalid", "config", False, True, True)
    # ---- OCR / AI（需求 14 的 ocr_* 与网络类错误，AI 走同一套语义）
    OCR_UNAVAILABLE = ErrorSpec("ocr_unavailable", "ocr", True, False)
    OCR_FAILED = ErrorSpec("ocr_failed", "ocr", True, False)
    LANGUAGE_DATA_MISSING = ErrorSpec("language_data_missing", "ocr", True, False)
    AI_UNCONFIGURED = ErrorSpec("ai_unconfigured", "ai", True, False)
    AI_AUTH_FAILED = ErrorSpec("ai_auth_failed", "ai", True, False)
    AI_RATE_LIMITED = ErrorSpec("ai_rate_limited", "ai", True, False)
    AI_TIMEOUT = ErrorSpec("ai_timeout", "ai", True, False)
    AI_SERVER_ERROR = ErrorSpec("ai_server_error", "ai", True, False)
    AI_RESPONSE_INVALID = ErrorSpec("ai_response_invalid", "ai", True, False)
    AI_SCHEMA_VIOLATION = ErrorSpec("ai_schema_violation", "ai", False, False)
    AI_EVIDENCE_MISSING = ErrorSpec("ai_evidence_missing", "ai", False, False)
    AI_REMOTE_IMAGES_DENIED = ErrorSpec("ai_remote_images_denied", "ai", False, False)
    BUDGET_EXCEEDED = ErrorSpec("budget_exceeded", "control", True, False)

    @property
    def code(self) -> str:
        return self.value.code

    @property
    def recoverable(self) -> bool:
        return self.value.recoverable

    @property
    def category(self) -> str:
        return self.value.category

    def __str__(self) -> str:  # pragma: no cover
        return self.code


class EbkitError(Exception):
    """携带错误码的领域异常。"""

    def __init__(self, code: ErrorCode, message: str, *, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}

    def to_json(self) -> dict:
        return {
            "code": self.code.code,
            "category": self.code.category,
            "recoverable": self.code.recoverable,
            "message": self.message,
            "detail": self.detail,
        }


class PasswordRequired(EbkitError):
    def __init__(self, message: str = "PDF 需要密码才能打开"):
        super().__init__(ErrorCode.PASSWORD_REQUIRED, message)


class UnreadableSource(EbkitError):
    def __init__(self, message: str, *, detail: dict | None = None):
        super().__init__(ErrorCode.UNREADABLE_SOURCE, message, detail=detail)


class AiError(EbkitError):
    """AI 调用相关错误，带 HTTP 状态与提供方名，便于降级决策与复核。"""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        provider: str | None = None,
        status: int | None = None,
        detail: dict | None = None,
    ):
        super().__init__(code, message, detail={**(detail or {}), "provider": provider,
                                                "http_status": status})
        self.provider = provider
        self.status = status


class BudgetExceeded(EbkitError):
    def __init__(self, message: str, *, detail: dict | None = None):
        super().__init__(ErrorCode.BUDGET_EXCEEDED, message, detail=detail)
