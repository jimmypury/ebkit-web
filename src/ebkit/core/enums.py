"""全部枚举定义（规格 2.1）。

约束（ARCH-03）：未知一律用专用枚举值或 None 表达，禁止用 False/0/"" 冒充确定结论。
"""

from __future__ import annotations

from enum import Enum


class StrEnum(str, Enum):
    """3.10 兼容的字符串枚举：序列化即字面值。"""

    def __str__(self) -> str:  # pragma: no cover - 便于日志输出
        return self.value


class BookType(StrEnum):
    NATIVE_PDF = "native_pdf"
    SCAN_PDF = "scan_pdf"
    MIXED_PDF = "mixed_pdf"
    UNKNOWN_PDF = "unknown_pdf"
    EPUB = "epub"
    TXT = "txt"
    SCAN_IMAGE_FOLDER = "scan_image_folder"


class ContentOrigin(StrEnum):
    NATIVE = "native"
    SCAN = "scan"
    MIXED = "mixed"
    UNKNOWN = "unknown"


class PageCountKind(StrEnum):
    PDF_PHYSICAL = "pdf_physical"
    IMAGE_ITEMS = "image_items"
    EPUB_FIXED_PAGES = "epub_fixed_pages"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


class TextLayerStatus(StrEnum):
    NATIVE = "native"
    OCR = "ocr"
    MIXED = "mixed"
    NONE = "none"
    UNUSABLE = "unusable"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


class TocValidity(StrEnum):
    VALID = "valid"
    PARTIAL = "partial"
    BROKEN = "broken"
    ABSENT = "absent"
    UNKNOWN = "unknown"


class TocKind(StrEnum):
    PDF_OUTLINE = "pdf_outline"
    EPUB_NCX = "epub_ncx"
    EPUB_NAV = "epub_nav"
    PAGE_LINKS = "page_links"


class PageKind(StrEnum):
    """页级形态（规格 ALG-06 页级判定表）。"""

    IMAGE_ONLY = "image_only"
    IMAGE_WITH_TEXT = "image_with_text"
    TEXT_NATIVE = "text_native"
    BLANK = "blank"
    MIXED_PAGE = "mixed_page"
    UNREADABLE = "unreadable"  # 该页解析失败，不计入任何分母


class BookmarkEligibility(StrEnum):
    """书签工具适用性（需求 7.1 预检矩阵）。"""

    ELIGIBLE = "eligible"
    NEEDS_TYPE_REVIEW = "needs_type_review"
    SKIP_NATIVE = "skip_unsupported_native_pdf"
    SKIP_EXISTING_TOC = "skip_existing_toc"
    REVIEW_EXISTING_TOC_BROKEN = "review_existing_toc_broken"
    SKIP_SIGNED = "skip_signed_pdf"
    SKIP_UNREADABLE = "skip_unreadable"
    SKIP_ENCRYPTED = "skip_encrypted"


class Tristate(StrEnum):
    """三态：导出时 UNKNOWN 必须写 null（G-03）。"""

    TRUE = "true"
    FALSE = "false"
    UNKNOWN = "unknown"

    @classmethod
    def of(cls, value: bool | None) -> "Tristate":
        if value is None:
            return cls.UNKNOWN
        return cls.TRUE if value else cls.FALSE

    def to_json(self) -> bool | None:
        if self is Tristate.UNKNOWN:
            return None
        return self is Tristate.TRUE


class AiProtocol(StrEnum):
    """AI 接入协议（默认不选，必须由配置显式指定）。"""

    OPENAI_CHAT = "openai_chat"  # POST {api_url}/chat/completions
    OPENAI_RESPONSES = "openai_responses"  # POST {api_url}/responses
    ANTHROPIC_MESSAGES = "anthropic_messages"  # POST {api_url}/v1/messages


class VisionTask(StrEnum):
    """视觉/多模态任务（规格 4.3）。每个任务对应一份 JSON Schema 与提示词模板。"""

    OCR_PAGE = "ocr_page"  # 整页文字转录
    PAGE_CLASSIFY = "page_classify"  # 页角色：封面/版权页/CIP/目录/正文
    COPYRIGHT_FIELDS = "copyright_fields"  # 版权页书目字段结构化
    TOC_EXTRACT = "toc_extract"  # 目录条目与层级（P1 范围，暂不启用）
    PAGE_NUMBER_READ = "page_number_read"  # 页码区域（需 bbox，默认不走 AI）


class StructuredMode(StrEnum):
    """结构化输出的实际实现方式，必须随结果落盘以便审计。"""

    AUTO = "auto"
    NATIVE_JSON_SCHEMA = "native_json_schema"
    TOOL_CALL = "tool_call"
    PROMPT_FALLBACK = "prompt_fallback"


class PageRole(StrEnum):
    """页角色（需求 M-01 的识别目标）。"""

    COVER = "cover"
    TITLE_PAGE = "title_page"
    COPYRIGHT = "copyright"
    CIP = "cip"
    TOC = "toc"
    BODY = "body"
    BACK_COVER = "back_cover"
    BLANK = "blank"
    UNKNOWN = "unknown"


class IdentifierRole(StrEnum):
    """标识符的版本归属（需求 6.4.6）。"""

    CURRENT_EDITION = "current_edition"
    ORIGINAL_EDITION = "original_edition"
    HARDCOVER = "hardcover"
    PAPERBACK = "paperback"
    EBOOK = "ebook"
    SET = "set"
    VOLUME = "volume"
    UNKNOWN = "unknown"


class ProvenanceSource(StrEnum):
    """字段来源优先级（需求 6.5 的默认顺序，序数越小优先级越高）。"""

    HUMAN = "human"
    PAGE_EVIDENCE = "page_evidence"
    AUTHORITATIVE_BIB = "authoritative_bib"
    FILE_METADATA = "file_metadata"
    OTHER_CANDIDATE = "other_candidate"
    FILENAME_GUESS = "filename_guess"

    @property
    def rank(self) -> int:
        order = [
            ProvenanceSource.HUMAN,
            ProvenanceSource.PAGE_EVIDENCE,
            ProvenanceSource.AUTHORITATIVE_BIB,
            ProvenanceSource.FILE_METADATA,
            ProvenanceSource.OTHER_CANDIDATE,
            ProvenanceSource.FILENAME_GUESS,
        ]
        return order.index(self)
