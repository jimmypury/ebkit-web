"""书签工具适用性预检（需求 7.1 的判定矩阵，纯函数）。

分类结果的直接消费者：决定某个 PDF 是否进入书签生成流程。判定顺序固定，
保证可复现；每个结论带 `reason_code`（对应需求 14 的状态/错误码）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..enums import BookmarkEligibility, BookType, TocValidity, Tristate


@dataclass(frozen=True, slots=True)
class PrecheckInput:
    book_type: str
    readable: bool
    needs_password: bool
    has_signature: bool | None
    toc_validity: str
    toc_structure_present: bool | None
    has_page_toc_links: bool | None
    signature_field_present: bool | None = None


@dataclass(frozen=True, slots=True)
class EligibilityVerdict:
    eligibility: str
    reason_code: str
    reason: str
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_eligible(self) -> bool:
        return self.eligibility == BookmarkEligibility.ELIGIBLE.value

    def to_json(self) -> dict:
        return {
            "eligibility": self.eligibility,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "notes": list(self.notes),
        }


def evaluate_eligibility(data: PrecheckInput) -> EligibilityVerdict:
    """按需求 7.1 表逐行判定（顺序即优先级）。"""
    notes: list[str] = []
    if data.has_page_toc_links is True:
        # 需求 2.2 / 7.1：页面内目录链接与 Outline 独立记录，不因此声称已有 Outline
        notes.append("existing_page_toc_links")

    if not data.readable:
        return EligibilityVerdict(
            BookmarkEligibility.SKIP_UNREADABLE.value,
            "parse_error",
            "PDF 无法解析或无法获得所需访问权限，停止处理该文件",
            tuple(notes),
        )

    if data.needs_password:
        return EligibilityVerdict(
            BookmarkEligibility.SKIP_ENCRYPTED.value,
            "password_required",
            "PDF 需要密码；未提供口令前不处理",
            tuple(notes),
        )

    if data.has_signature is True:
        return EligibilityVerdict(
            BookmarkEligibility.SKIP_SIGNED.value,
            "signed_pdf",
            "文件含数字签名，默认跳过：首版不承诺新增书签后签名状态保持不变",
            tuple(notes),
        )

    if data.has_signature is None and data.signature_field_present is True:
        # 保守处理：存在签名域但无法确认是否已签名时，按需求 7.1 仍然跳过
        return EligibilityVerdict(
            BookmarkEligibility.SKIP_SIGNED.value,
            "signature_state_unknown",
            "存在签名表单域但无法确认签名状态，保守跳过（需人工确认）",
            tuple(notes),
        )

    if data.toc_validity in (TocValidity.VALID.value, TocValidity.PARTIAL.value):
        return EligibilityVerdict(
            BookmarkEligibility.SKIP_EXISTING_TOC.value,
            "existing_toc",
            "已有有效或部分有效的内置导航，跳过并导出已有导航信息，不自动替换",
            tuple(notes),
        )

    if (
        data.toc_structure_present is True
        and data.toc_validity == TocValidity.BROKEN.value
    ):
        return EligibilityVerdict(
            BookmarkEligibility.REVIEW_EXISTING_TOC_BROKEN.value,
            "existing_toc_broken",
            "已有导航结构但全部目标失效，转人工复核；P0 不静默重建",
            tuple(notes),
        )

    if data.book_type == BookType.NATIVE_PDF.value:
        return EligibilityVerdict(
            BookmarkEligibility.SKIP_NATIVE.value,
            "unsupported_native_pdf",
            "原生 PDF（即使没有书签）不在首版书签生成范围内",
            tuple(notes),
        )

    if data.book_type in (BookType.MIXED_PDF.value, BookType.UNKNOWN_PDF.value):
        return EligibilityVerdict(
            BookmarkEligibility.NEEDS_TYPE_REVIEW.value,
            "type_review_required",
            "混合或无法确定的 PDF 需先完成类型复核，未确认适用前不生成",
            tuple(notes),
        )

    if data.book_type == BookType.SCAN_PDF.value:
        return EligibilityVerdict(
            BookmarkEligibility.ELIGIBLE.value,
            "eligible_scan_pdf",
            "扫描 PDF 且无有效内置导航，进入书签处理流程；已有 OCR 文本层时优先复用",
            tuple(notes),
        )

    # 非 PDF（epub/txt/图片书册）不属于书签工具输入
    return EligibilityVerdict(
        BookmarkEligibility.NEEDS_TYPE_REVIEW.value,
        "not_a_pdf",
        f"book_type={data.book_type} 不是 PDF，书签工具不处理",
        tuple(notes),
    )


def tristate_json(value: Tristate) -> bool | None:
    return value.to_json()
