"""复核项生成（规格 6.8、9.3 的分类阶段子集，纯函数）。

输入是分类记录（`app.classify.ClassifyRecord.to_json()` 的结果），输出结构化
`ReviewItem`。严重度分三级（规格 9.3）：

* `blocking` —— 阻断自动结论：形态无法确定、解析失败、权限受限、加密未解锁、
  已有导航全部失效；
* `warning`  —— 不阻断但需注意：弱主导分类、混合形态、低分辨率、抽样页解析失败；
* `info`     —— 记录性：仅有页面内目录链接、已签名而被跳过。

排序键固定为 `(severity 序数, path, problem_code, item_id)`，保证报告可比对。
"""

from __future__ import annotations

from dataclasses import dataclass, field

SEVERITY_ORDER = ("blocking", "warning", "info")

#: 问题码 → (严重度, 人类可读原因, 建议动作)
PROBLEM_CATALOG: dict[str, tuple[str, str, str]] = {
    "classification_unknown": (
        "blocking",
        "有效样本不足或无主导形态，未对 book_type 下结论",
        "人工确认形态；或提高 --samples 后重跑，仍不确定则手工指定类型",
    ),
    "unreadable_source": (
        "blocking",
        "文件无法解析或无法读取",
        "检查文件是否损坏/权限；确认后从藏书中排除或修复",
    ),
    "parse_error": (
        "blocking",
        "解析过程中出现错误",
        "查看 errors[].detail 定位页；必要时用其他阅读器验证文件完整性",
    ),
    "password_required": (
        "blocking",
        "PDF 已加密且未提供口令，未执行形态分类",
        "用 --password-env 提供口令后重跑；否则保持未分类状态",
    ),
    "restricted_permissions": (
        "blocking",
        "文档权限禁止提取文本，未对文本层下结论",
        "人工确认授权后再处理；不得据此认定「无文本」",
    ),
    "existing_toc_broken": (
        "blocking",
        "已有导航结构但全部目标失效",
        "人工复核既有导航；P0 不自动重建",
    ),
    "classification_uncertain": (
        "warning",
        "主导形态未达 0.90，仅弱主导（CLS-D5）",
        "抽查若干页确认形态；确认后可接受当前结论",
    ),
    "mixed_content": (
        "warning",
        "扫描页与原生页占比均达到 0.15，判为混合 PDF",
        "确认是否需要按章节分别处理；书签流程需先完成类型复核",
    ),
    "low_resolution": (
        "warning",
        "扫描分辨率偏低（清晰度风险）",
        "评估是否需要重新扫描；分辨率不能证明缺页",
    ),
    "page_parse_error": (
        "warning",
        "部分抽样页解析失败",
        "查看 errors[].detail.pages；若集中在同一区间需检查文件",
    ),
    "budget_exceeded": (
        "warning",
        "单文件处理超时被中止",
        "提高 --timeout 或单独处理该文件",
    ),
    "has_page_toc_links": (
        "info",
        "仅有页面内目录链接，没有 PDF Outline",
        "可按配置生成独立 Outline；不会删除既有页面链接",
    ),
    "signed_pdf": (
        "info",
        "文件含数字签名，已按默认策略跳过书签流程",
        "如需处理需接受签名可能失效的后果，另行决策",
    ),
}


@dataclass(frozen=True, slots=True)
class ReviewItem:
    item_id: str
    severity: str
    problem_code: str
    reason: str
    suggestion: str
    path: str
    file_name: str
    resource_id: str | None
    book_type: str
    classification_confidence: float | None
    evidence: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "item_id": self.item_id,
            "severity": self.severity,
            "problem_code": self.problem_code,
            "reason": self.reason,
            "suggestion": self.suggestion,
            "path": self.path,
            "file_name": self.file_name,
            "resource_id": self.resource_id,
            "book_type": self.book_type,
            "classification_confidence": self.classification_confidence,
            "evidence": self.evidence,
        }


def _problem_codes(rec: dict) -> list[str]:
    """从一条分类记录中抽取问题码（去重、稳定顺序）。"""
    codes: list[str] = []
    for err in rec.get("errors") or []:
        code = err.get("code")
        if code in PROBLEM_CATALOG:
            codes.append(code)
    for tag in rec.get("tags_auto") or []:
        if tag in PROBLEM_CATALOG:
            codes.append(tag)
    elig = (rec.get("eligibility") or {}).get("reason_code")
    if elig in PROBLEM_CATALOG:
        codes.append(elig)
    if (rec.get("shape") or {}).get("rule_id", "").startswith("CLS-D6"):
        codes.append("classification_unknown")
    # 去重保持首次出现顺序
    seen: set[str] = set()
    return [c for c in codes if not (c in seen or seen.add(c))]


def _evidence(rec: dict, code: str) -> dict:
    shape = rec.get("shape") or {}
    ev: dict = {
        "rule_id": shape.get("rule_id"),
        "kind_ratios": shape.get("kind_ratios"),
        "effective_samples": shape.get("effective_samples"),
        "sampled_pages": (shape.get("sampled_pages") or [])[:8],
        "text_layer_status": rec.get("text_layer_status"),
        "page_count_local": rec.get("page_count_local"),
    }
    if code in ("unreadable_source", "parse_error", "page_parse_error", "budget_exceeded"):
        ev["errors"] = rec.get("errors")
    if code == "low_resolution":
        ev["clarity"] = rec.get("clarity")
    if code in ("existing_toc_broken", "has_page_toc_links"):
        ev["outline"] = rec.get("outline")
        ev["has_page_toc_links"] = rec.get("has_page_toc_links")
    if code in ("password_required", "restricted_permissions", "signed_pdf"):
        ev["encryption"] = rec.get("encryption")
    return ev


def collect_review_items(records: list[dict]) -> list[ReviewItem]:
    """生成排序后的复核清单。"""
    items: list[ReviewItem] = []
    for rec in records:
        for code in _problem_codes(rec):
            severity, reason, suggestion = PROBLEM_CATALOG[code]
            items.append(
                ReviewItem(
                    item_id="",  # 排序后统一编号，保证 ID 与报告顺序一致
                    severity=severity,
                    problem_code=code,
                    reason=reason,
                    suggestion=suggestion,
                    path=rec.get("path", ""),
                    file_name=rec.get("file_name", ""),
                    resource_id=rec.get("resource_id"),
                    book_type=rec.get("book_type", "unknown_pdf"),
                    classification_confidence=rec.get("classification_confidence"),
                    evidence=_evidence(rec, code),
                )
            )
    items.sort(
        key=lambda it: (SEVERITY_ORDER.index(it.severity), it.path, it.problem_code)
    )
    return [
        ReviewItem(
            item_id=f"rv-{i:04d}",
            severity=it.severity,
            problem_code=it.problem_code,
            reason=it.reason,
            suggestion=it.suggestion,
            path=it.path,
            file_name=it.file_name,
            resource_id=it.resource_id,
            book_type=it.book_type,
            classification_confidence=it.classification_confidence,
            evidence=it.evidence,
        )
        for i, it in enumerate(items, start=1)
    ]


def severity_counts(items: list[ReviewItem]) -> dict[str, int]:
    out = {s: 0 for s in SEVERITY_ORDER}
    for it in items:
        out[it.severity] += 1
    return out
