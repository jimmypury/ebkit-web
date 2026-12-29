"""ALG-06 PDF 形态分类（纯函数，可单测）。

对应需求 6.2「PDF 类型判断使用分布式抽样或全页统计……不能仅检查第一页，也不能
仅凭『存在文本』判为原生」与需求 2.2「增加混合 PDF 和无法确定两种状态」。

分成三步：
1. `plan_sample_pages`  —— 抽样规划（首尾 + 均匀分布）
2. `classify_page`      —— 页级判定（规则 CLS-P*）
3. `classify_document`  —— 书级判定（规则 CLS-D*）+ 文本层判定（规则 CLS-T*）

所有阈值来自 `ShapeThresholds`，代码中不出现裸字面量（规格 9.2）。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..enums import BookType, ContentOrigin, PageKind, TextLayerStatus
from ..models.pdfstats import PageShapeStats, PageVerdict, ShapeVerdict


@dataclass(frozen=True, slots=True)
class ShapeThresholds:
    """ALG-06 的全部阈值（建议初值，须用实际藏书样本校准）。"""

    # 抽样
    max_uniform_samples: int = 24
    head_pages: int = 3
    tail_pages: int = 2
    min_effective_samples: int = 3

    # 页级
    full_page_image_cover: float = 0.85
    ocr_text_chars_min: int = 20
    text_area_ratio_min: float = 0.02
    garbled_ratio_max: float = 0.20
    blank_img_cover_max: float = 0.20

    # 封面/封底排除（CLS-D0，见函数文档：来自 ./pdfs 真实样本的校准）
    cover_window_pages: int = 2

    # 书级
    dominant_ratio: float = 0.90
    mixed_min_ratio: float = 0.15
    weak_dominant_ratio: float = 0.60
    mixed_confidence_cap: float = 80.0
    confidence_base: float = 60.0
    confidence_span: float = 40.0
    weak_confidence_base: float = 45.0
    weak_confidence_span: float = 25.0

    # 文本层
    unusable_garbled_ratio: float = 0.20


DEFAULT_THRESHOLDS = ShapeThresholds()

#: 参与形态统计的页类型（BLANK 与 UNREADABLE 不计入分母，见 ALG-06）
COUNTED_KINDS = (
    PageKind.IMAGE_ONLY,
    PageKind.IMAGE_WITH_TEXT,
    PageKind.TEXT_NATIVE,
    PageKind.MIXED_PAGE,
)


def plan_sample_pages(
    page_count: int, thresholds: ShapeThresholds = DEFAULT_THRESHOLDS
) -> tuple[int, ...]:
    """规划抽样页（1-based，升序去重）。

    规则：前 `head_pages` 页 + 后 `tail_pages` 页 + 全书均匀 `max_uniform_samples` 页。
    页数很少时自然退化为全书；绝不只看第一页（需求 6.2）。
    """
    if page_count <= 0:
        return ()
    n = page_count
    pages: set[int] = set()
    for p in range(1, min(thresholds.head_pages, n) + 1):
        pages.add(p)
    for p in range(max(1, n - thresholds.tail_pages + 1), n + 1):
        pages.add(p)

    k = min(thresholds.max_uniform_samples, n)
    if k > 0:
        # 均匀取样：把 1..n 分成 k 段，取每段中点，保证覆盖中部
        for i in range(k):
            pos = int((i + 0.5) * n / k) + 1
            pages.add(min(max(pos, 1), n))
    return tuple(sorted(pages))


def is_full_page_image(
    stats: PageShapeStats, thresholds: ShapeThresholds = DEFAULT_THRESHOLDS
) -> bool:
    """是否“整页图像”。

    阈值判定放在领域层（规格 9.2：阈值不得散落在适配器里）。适配器只提供
    `largest_image_cover_ratio`（单幅最大图像的覆盖比）与 `img_cover_ratio`
    （所有图像并集覆盖比）；后者用于把整页切成上下多条的扫描页也算作整页图像。
    若适配器已显式给出 `full_page_image`，则尊重该结论。
    """
    if stats.full_page_image is not None:
        return bool(stats.full_page_image)
    candidates = [
        r
        for r in (stats.largest_image_cover_ratio, stats.img_cover_ratio)
        if r is not None
    ]
    if not candidates:
        return False
    return max(candidates) >= thresholds.full_page_image_cover


def classify_page(
    stats: PageShapeStats, thresholds: ShapeThresholds = DEFAULT_THRESHOLDS
) -> PageVerdict:
    """页级判定（ALG-06 页级判定表）。"""
    p = stats.pdf_page
    if not stats.readable:
        return PageVerdict(p, PageKind.UNREADABLE, "CLS-P0-unreadable", stats)

    chars = stats.text_chars if stats.text_chars is not None else 0
    text_ratio = stats.text_area_ratio
    img_ratio = stats.img_cover_ratio if stats.img_cover_ratio is not None else 0.0
    garbled = stats.garbled_ratio if stats.garbled_ratio is not None else 0.0
    full_img = is_full_page_image(stats, thresholds)

    if full_img and chars < thresholds.ocr_text_chars_min:
        return PageVerdict(p, PageKind.IMAGE_ONLY, "CLS-P1-full-image-no-text", stats)
    if full_img and chars >= thresholds.ocr_text_chars_min:
        return PageVerdict(p, PageKind.IMAGE_WITH_TEXT, "CLS-P2-full-image-with-text", stats)
    if (
        not full_img
        and text_ratio is not None
        and text_ratio >= thresholds.text_area_ratio_min
        and garbled < thresholds.garbled_ratio_max
    ):
        return PageVerdict(p, PageKind.TEXT_NATIVE, "CLS-P3-text-native", stats)
    if chars == 0 and img_ratio < thresholds.blank_img_cover_max:
        return PageVerdict(p, PageKind.BLANK, "CLS-P4-blank", stats)
    return PageVerdict(p, PageKind.MIXED_PAGE, "CLS-P5-mixed", stats)


def _split_cover_pages(
    verdicts: list[PageVerdict],
    page_count: int | None,
    thresholds: ShapeThresholds,
) -> tuple[list[PageVerdict], tuple[int, ...]]:
    """CLS-D0：把首/末若干页中的整页图像页作为封面/封底排除出主导判定分母。

    校准依据（./pdfs 真实样本）：绝大多数原生电子书带一张整页图像封面（有时还有
    封底），抽样必然包含首尾页，于是「原生页占比」被压到 0.90 以下，导致正常原生
    书被判为弱主导并全部转人工复核。封面不是正文内容，把它移出分母比放宽 0.90
    主导阈值更精确，也不会掩盖正文里的图像页。

    * 只排除「首 N 页 / 末 N 页」且形态为整页图像（image_only / image_with_text）的页；
    * 正文中的整页图像一律保留在分母内；
    * 被排除的页号必须出现在 `excluded_cover_pages` 中（证据可见，G-02）。
    """
    if not page_count or thresholds.cover_window_pages <= 0:
        return list(verdicts), ()
    window = min(thresholds.cover_window_pages, max(1, page_count // 2))
    front = set(range(1, window + 1))
    back = set(range(max(1, page_count - window + 1), page_count + 1))
    cover_zone = front | back
    body: list[PageVerdict] = []
    excluded: list[int] = []
    for v in verdicts:
        if v.pdf_page in cover_zone and v.kind in SCAN_KINDS:
            excluded.append(v.pdf_page)
        else:
            body.append(v)
    return body, tuple(sorted(excluded))


def _ratios(verdicts: list[PageVerdict]) -> tuple[dict[str, int], dict[str, float], int]:
    counts: dict[str, int] = {k.value: 0 for k in PageKind}
    for v in verdicts:
        counts[v.kind.value] += 1
    effective = sum(counts[k.value] for k in COUNTED_KINDS)
    ratios = {
        k.value: (counts[k.value] / effective if effective else 0.0) for k in COUNTED_KINDS
    }
    return {k: v for k, v in counts.items() if v}, ratios, effective


def _text_layer_status(
    verdicts: list[PageVerdict],
    ratios: dict[str, float],
    effective: int,
    thresholds: ShapeThresholds,
) -> tuple[TextLayerStatus, str]:
    """文本层状态独立判定（CLS-T*）。

    与 book_type 解耦：扫描 PDF 可以有 OCR 层，原生 PDF 也可能文本不可用
    （需求 2.2、6.2）。

    校准说明（来自 ./pdfs 真实样本）：早期版本对「28 页整页无文本 + 1 页原生
    文本」这类扫描书给出 `native`，属于以极少数页覆盖全书结论。现在要求某一
    侧至少达到 `mixed_min_ratio` 才能作为部分结论，否则一律记 `mixed`，
    并在规则 ID 中标明 sparse-text。
    """
    readable = [v for v in verdicts if v.kind is not PageKind.UNREADABLE]
    if not readable:
        return TextLayerStatus.UNKNOWN, "CLS-T0-no-readable-page"

    text_pages = [v for v in readable if (v.stats.text_chars or 0) > 0]
    if not text_pages:
        return TextLayerStatus.NONE, "CLS-T1-no-text-anywhere"

    garbled_vals = [
        v.stats.garbled_ratio for v in text_pages if v.stats.garbled_ratio is not None
    ]
    if garbled_vals:
        mean_garbled = sum(garbled_vals) / len(garbled_vals)
        if mean_garbled >= thresholds.unusable_garbled_ratio:
            return TextLayerStatus.UNUSABLE, "CLS-T2-garbled-text"

    if effective == 0:
        return TextLayerStatus.UNKNOWN, "CLS-T0-no-effective-sample"

    native_r = ratios.get(PageKind.TEXT_NATIVE.value, 0.0)
    ocr_r = ratios.get(PageKind.IMAGE_WITH_TEXT.value, 0.0)
    if native_r >= thresholds.dominant_ratio:
        return TextLayerStatus.NATIVE, "CLS-T3-native-dominant"
    if ocr_r >= thresholds.dominant_ratio:
        return TextLayerStatus.OCR, "CLS-T4-ocr-dominant"
    if native_r >= thresholds.mixed_min_ratio and ocr_r >= thresholds.mixed_min_ratio:
        return TextLayerStatus.MIXED, "CLS-T5-both-present"
    if native_r >= thresholds.mixed_min_ratio and ocr_r == 0.0:
        return TextLayerStatus.NATIVE, "CLS-T6-native-partial"
    if ocr_r >= thresholds.mixed_min_ratio and native_r == 0.0:
        return TextLayerStatus.OCR, "CLS-T7-ocr-partial"
    # 有文本但任一侧都未达到 mixed_min_ratio：不允许用极少数页代表全书
    return TextLayerStatus.MIXED, "CLS-T9-sparse-text"


def classify_pages(
    page_stats: list[PageShapeStats], thresholds: ShapeThresholds = DEFAULT_THRESHOLDS
) -> list[PageVerdict]:
    """批量页级判定（顺序与输入一致）。"""
    return [classify_page(s, thresholds) for s in page_stats]


SCAN_KINDS = (PageKind.IMAGE_ONLY, PageKind.IMAGE_WITH_TEXT)


def classify_document(
    page_stats: list[PageShapeStats],
    *,
    sampled_pages: tuple[int, ...] | None = None,
    thresholds: ShapeThresholds = DEFAULT_THRESHOLDS,
    page_verdicts: list[PageVerdict] | None = None,
    page_count: int | None = None,
) -> ShapeVerdict:
    """书级判定（ALG-06 书级判定表 + 封面排除 CLS-D0 + 弱主导回退 CLS-D5）。"""
    verdicts = page_verdicts if page_verdicts is not None else classify_pages(page_stats, thresholds)
    body, excluded_cover = _split_cover_pages(verdicts, page_count, thresholds)
    counts_all, _, _ = _ratios(verdicts)
    counts, ratios, effective = _ratios(body)
    cover_reverted = False
    if effective < thresholds.min_effective_samples and excluded_cover:
        # 排除封面后样本不足 → 撤销排除，保留全部页（并记录标记）
        body, excluded_cover, cover_reverted = verdicts, (), True
        counts, ratios, effective = _ratios(body)
    pages = sampled_pages if sampled_pages is not None else tuple(s.pdf_page for s in page_stats)

    scan_r = ratios.get(PageKind.IMAGE_ONLY.value, 0.0) + ratios.get(
        PageKind.IMAGE_WITH_TEXT.value, 0.0
    )
    native_r = ratios.get(PageKind.TEXT_NATIVE.value, 0.0)
    text_layer, text_rule = _text_layer_status(verdicts, ratios, effective, thresholds)

    def build(
        book_type: BookType,
        origin: ContentOrigin,
        conf: float | None,
        rule_id: str,
        explanation: list[str],
        needs_review: bool,
        flags: list[str],
    ) -> ShapeVerdict:
        all_flags = list(flags)
        if cover_reverted:
            all_flags.append("cover_exclusion_reverted")
        if excluded_cover:
            all_flags.append("cover_pages_excluded")
        return ShapeVerdict(
            book_type=book_type.value,
            content_origin=origin.value,
            classification_confidence=conf,
            text_layer_status=text_layer.value,
            rule_id=rule_id,
            explanation=tuple(explanation + [text_rule]),
            kind_counts=counts,
            kind_ratios=ratios,
            effective_samples=effective,
            sampled_pages=tuple(pages),
            needs_review=needs_review,
            flags=tuple(sorted(set(all_flags))),
            kind_counts_all=counts_all,
            excluded_cover_pages=excluded_cover,
        )

    # CLS-D4：有效样本不足或全部解析失败 → 无法确定（不猜）
    if effective < thresholds.min_effective_samples:
        return build(
            BookType.UNKNOWN_PDF,
            ContentOrigin.UNKNOWN,
            None,
            "CLS-D4-insufficient-samples",
            [
                f"有效样本 {effective} < {thresholds.min_effective_samples}，"
                f"无法判定形态（不得猜测）"
            ],
            True,
            ["classification_unknown"],
        )

    # CLS-D1：扫描主导
    if scan_r >= thresholds.dominant_ratio:
        conf = thresholds.confidence_base + thresholds.confidence_span * scan_r
        return build(
            BookType.SCAN_PDF,
            ContentOrigin.SCAN,
            min(100.0, conf),
            "CLS-D1-scan-dominant",
            [f"整页图像页占比 {scan_r:.3f} >= {thresholds.dominant_ratio}"],
            False,
            ["scanned"],
        )

    # CLS-D2：原生主导
    if native_r >= thresholds.dominant_ratio:
        conf = thresholds.confidence_base + thresholds.confidence_span * native_r
        return build(
            BookType.NATIVE_PDF,
            ContentOrigin.NATIVE,
            min(100.0, conf),
            "CLS-D2-native-dominant",
            [f"原生文本页占比 {native_r:.3f} >= {thresholds.dominant_ratio}"],
            False,
            ["native"],
        )

    # CLS-D3：混合（两者均达到 mixed_min_ratio）→ 置信度封顶且必然复核
    if scan_r >= thresholds.mixed_min_ratio and native_r >= thresholds.mixed_min_ratio:
        conf = min(
            thresholds.mixed_confidence_cap,
            thresholds.confidence_base + thresholds.confidence_span * max(scan_r, native_r),
        )
        return build(
            BookType.MIXED_PDF,
            ContentOrigin.MIXED,
            conf,
            "CLS-D3-mixed",
            [
                f"扫描页占比 {scan_r:.3f} 与原生页占比 {native_r:.3f} 均 >= "
                f"{thresholds.mixed_min_ratio}"
            ],
            True,
            ["mixed_content", "needs_review"],
        )

    # CLS-D5：弱主导（未达 0.9，另一侧也未达 0.15；多为大量 mixed_page）
    #   —— 需求 2.2 要求避免强制二选一，因此给出低置信度结论 + 强制复核，
    #      而不是把它伪装成高可信的 native/scan。
    dominant, dom_type, dom_origin, dom_flag = (
        (scan_r, BookType.SCAN_PDF, ContentOrigin.SCAN, "scanned")
        if scan_r >= native_r
        else (native_r, BookType.NATIVE_PDF, ContentOrigin.NATIVE, "native")
    )
    if dominant >= thresholds.weak_dominant_ratio:
        conf = thresholds.weak_confidence_base + thresholds.weak_confidence_span * dominant
        return build(
            dom_type,
            dom_origin,
            min(thresholds.mixed_confidence_cap, conf),
            "CLS-D5-weak-dominant",
            [
                f"主导占比 {dominant:.3f} 落在 [{thresholds.weak_dominant_ratio}, "
                f"{thresholds.dominant_ratio}) 区间，结论需人工复核"
            ],
            True,
            [dom_flag, "classification_uncertain", "needs_review"],
        )

    # CLS-D6：无任何主导 → 无法确定
    return build(
        BookType.UNKNOWN_PDF,
        ContentOrigin.UNKNOWN,
        None,
        "CLS-D6-no-dominant",
        [
            f"扫描页占比 {scan_r:.3f}、原生页占比 {native_r:.3f} 均无主导，"
            f"混合页占比 {ratios.get(PageKind.MIXED_PAGE.value, 0.0):.3f}"
        ],
        True,
        ["classification_unknown", "needs_review"],
    )
