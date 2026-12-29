"""形态分类与适用性判定（ALG-06、需求 7.1）。"""

from __future__ import annotations

from .eligibility import EligibilityVerdict, PrecheckInput, evaluate_eligibility
from .pdf_shape import (
    DEFAULT_THRESHOLDS,
    SCAN_KINDS,
    ShapeThresholds,
    classify_document,
    classify_page,
    classify_pages,
    is_full_page_image,
    plan_sample_pages,
)
from .rects import coverage_ratio, union_area

__all__ = [
    "DEFAULT_THRESHOLDS",
    "EligibilityVerdict",
    "PrecheckInput",
    "ShapeThresholds",
    "SCAN_KINDS",
    "classify_document",
    "classify_page",
    "classify_pages",
    "is_full_page_image",
    "coverage_ratio",
    "evaluate_eligibility",
    "plan_sample_pages",
    "union_area",
]
