"""PDF 分类用例（规格 7.1 的 S2/S3/S4 + 需求 7.1 预检）。

流程：identify（内容身份）→ probe（打开、加密、签名、页数）→ classify（ALG-06）
→ outline 归纳 → clarity（ALG-19 子集）→ eligibility（需求 7.1）。

每个资源独立成一条记录；单本失败只在该记录内表达为错误码，不影响批次（G-08）。
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .. import CAPABILITIES, SCHEMA_VERSION, SCORING_VERSION, __version__
from ..core.classify import (
    DEFAULT_THRESHOLDS,
    SCAN_KINDS,
    PrecheckInput,
    ShapeThresholds,
    classify_document,
    classify_pages,
    evaluate_eligibility,
    plan_sample_pages,
)
from ..core.enums import BookType, PageCountKind, TextLayerStatus, Tristate
from ..core.errors import EbkitError, ErrorCode
from ..core.models.pdfstats import PageShapeStats
from ..core.outline import summarize_outline
from ..core.quality import PageClaritySample, assess_clarity
from ..infra.hashing import fast_stat, file_resource_id, sha256_file, short_id


@dataclass(frozen=True, slots=True)
class ClassifyOptions:
    """可 pickle 的运行选项（子进程需要传递）。"""

    compute_hash: bool = True
    include_page_stats: bool = False
    max_uniform_samples: int = 24
    head_pages: int = 3
    tail_pages: int = 2
    collect_vector_stats: bool = False
    toc_link_probe_pages: int = 12
    password: str | None = None

    def thresholds(self) -> ShapeThresholds:
        return ShapeThresholds(
            max_uniform_samples=self.max_uniform_samples,
            head_pages=self.head_pages,
            tail_pages=self.tail_pages,
        )


@dataclass
class ClassifyRecord:
    path: str
    file_name: str
    file_size: int | None = None
    resource_id: str | None = None
    id_short: str | None = None
    identity_method: str = "not_computed"
    fast_stat: dict | None = None

    book_type: str = BookType.UNKNOWN_PDF.value
    content_origin: str = "unknown"
    classification_confidence: float | None = None
    text_layer_status: str = TextLayerStatus.UNKNOWN.value
    page_count_local: int | None = None
    page_count_kind: str = PageCountKind.UNKNOWN.value

    shape: dict | None = None
    outline: dict | None = None
    has_page_toc_links: bool | None = None
    encryption: dict = field(default_factory=dict)
    info: dict = field(default_factory=dict)
    clarity: dict | None = None
    eligibility: dict | None = None

    tags_auto: list[str] = field(default_factory=list)
    review_status: str = "not_needed"
    errors: list[dict] = field(default_factory=list)
    timings_ms: dict = field(default_factory=dict)
    page_stats: list[dict] | None = None

    def to_json(self) -> dict:
        data = asdict(self)
        return {k: v for k, v in data.items() if not (k == "page_stats" and v is None)}


def _elapsed_ms(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def classify_pdf(path: Path, options: ClassifyOptions, reader: Any | None = None) -> ClassifyRecord:
    """对单个 PDF 执行分类。任何异常都转成记录内的错误项。"""
    from ..adapters.pdf_pymupdf.reader import PyMuPdfReader  # 延迟导入：领域测试无需 fitz

    p = Path(path)
    rec = ClassifyRecord(path=str(p), file_name=p.name)
    thresholds = options.thresholds()

    # ---- fast stat（4.4）
    try:
        fs = fast_stat(p)
        rec.file_size = fs.size
        rec.fast_stat = fs.to_json()
    except OSError as exc:
        rec.errors.append(
            {
                "code": ErrorCode.UNREADABLE_SOURCE.code,
                "message": f"stat 失败：{exc}",
                "recoverable": True,
            }
        )
        rec.review_status = "pending"
        return rec

    # ---- identify（ALG-05）
    if options.compute_hash:
        t0 = time.monotonic()
        try:
            digest = sha256_file(p)
            rec.resource_id = file_resource_id(digest)
            rec.id_short = short_id(rec.resource_id)
            rec.identity_method = "sha256_full"
        except OSError as exc:
            rec.errors.append(
                {
                    "code": ErrorCode.UNREADABLE_SOURCE.code,
                    "message": f"读取文件计算 hash 失败：{exc}",
                    "recoverable": True,
                }
            )
        rec.timings_ms["hash"] = _elapsed_ms(t0)

    rdr = reader or PyMuPdfReader(collect_vector_stats=options.collect_vector_stats)

    # ---- probe（S3）
    t0 = time.monotonic()
    try:
        handle = rdr.open(p, options.password)
    except EbkitError as exc:
        rec.errors.append(exc.to_json())
        rec.timings_ms["probe"] = _elapsed_ms(t0)
        rec.book_type = BookType.UNKNOWN_PDF.value
        rec.review_status = "pending"
        rec.tags_auto = sorted({"parse_error", "needs_review"})
        rec.eligibility = evaluate_eligibility(
            PrecheckInput(
                book_type=rec.book_type,
                readable=False,
                needs_password=exc.code is ErrorCode.PASSWORD_REQUIRED,
                has_signature=None,
                toc_validity="unknown",
                toc_structure_present=None,
                has_page_toc_links=None,
            )
        ).to_json()
        return rec

    try:
        sig_info = (
            handle.signature_info() if hasattr(handle, "signature_info") else {}
        )
        rec.encryption = {
            "is_encrypted": handle.is_encrypted,
            "needs_password": handle.needs_password,
            "has_signature": handle.has_signature,
            "signature_field_present": sig_info.get("has_signature_field"),
            "signature_signed_pages": sig_info.get("signed_pages") or [],
            "sigflags": sig_info.get("sigflags"),
            "permissions": getattr(handle, "permissions", None),
            "text_extraction_allowed": getattr(handle, "text_extraction_allowed", None),
            "authenticated": getattr(handle, "authenticated", None),
            "needs_pass_at_open": getattr(handle, "needs_pass_at_open", None),
            "is_repaired": getattr(handle, "is_repaired", None),
        }
        rec.info = {
            k: v
            for k, v in (handle.info_dict() or {}).items()
            if k in ("title", "author", "producer", "creator", "format", "encryption")
        }
        page_count = handle.page_count
        rec.page_count_local = page_count
        rec.page_count_kind = PageCountKind.PDF_PHYSICAL.value
        rec.timings_ms["probe"] = _elapsed_ms(t0)

        if handle.needs_password:
            # 需求 14：加密文件保留已获得信息并明确跳过，不猜测内容形态
            rec.errors.append(
                {
                    "code": ErrorCode.PASSWORD_REQUIRED.code,
                    "message": "PDF 已加密且未提供密码，未执行形态分类",
                    "recoverable": True,
                }
            )
            rec.review_status = "pending"
            rec.tags_auto = sorted({"encrypted", "needs_review"})
            rec.eligibility = evaluate_eligibility(
                PrecheckInput(
                    book_type=rec.book_type,
                    readable=True,
                    needs_password=True,
                    has_signature=handle.has_signature,
                    toc_validity="unknown",
                    toc_structure_present=None,
                    has_page_toc_links=None,
                )
            ).to_json()
            return rec

        # ---- classify（S4 / ALG-06）
        t0 = time.monotonic()
        sampled = plan_sample_pages(page_count, thresholds)
        stats: list[PageShapeStats] = [handle.page_shape_stats(p_) for p_ in sampled]
        page_verdicts = classify_pages(stats, thresholds)
        verdict = classify_document(
            stats,
            sampled_pages=sampled,
            thresholds=thresholds,
            page_verdicts=page_verdicts,
            page_count=page_count,
        )
        rec.timings_ms["classify"] = _elapsed_ms(t0)

        rec.book_type = verdict.book_type
        rec.content_origin = verdict.content_origin
        rec.classification_confidence = verdict.classification_confidence
        rec.text_layer_status = verdict.text_layer_status
        rec.shape = verdict.to_json()
        if options.include_page_stats:
            rec.page_stats = [s.to_json() for s in stats]

        # ---- outline（S5 子集）
        t0 = time.monotonic()
        items = handle.outline_items()
        summary = summarize_outline(items, page_count, checked=items is not None)
        rec.outline = summary.to_json()
        probe_pages = list(sampled[: options.toc_link_probe_pages])
        rec.has_page_toc_links = handle.has_page_toc_links(probe_pages)
        rec.timings_ms["outline"] = _elapsed_ms(t0)

        # ---- clarity（ALG-19 子集）
        # 需求 6.6：清晰度是扫描件的质量维度。原生排版页里的插图分辨率不能代表
        # 全书清晰度，因此只取被判为整页图像的页（image_only / image_with_text）。
        clarity_samples: list[PageClaritySample] = []
        scan_like = rec.content_origin in ("scan", "mixed")
        for v in page_verdicts if scan_like else []:
            if v.kind not in SCAN_KINDS:
                continue
            s = v.stats
            short_pt = None
            try:
                geo = handle.page_geometry(s.pdf_page)
                short_pt = min(geo.display_width, geo.display_height)
            except Exception:
                short_pt = None
            clarity_samples.append(
                PageClaritySample(
                    pdf_page=s.pdf_page,
                    short_edge_px=s.largest_image_short_edge_px,
                    page_short_edge_pt=short_pt,
                )
            )
        if clarity_samples:
            rec.clarity = assess_clarity(clarity_samples).to_json()
        else:
            rec.clarity = {
                "verdict": "not_applicable",
                "basis": (
                    "no_scanned_page_in_sample"
                    if scan_like
                    else "native_document_clarity_not_applicable"
                ),
                "median_short_edge_px": None,
                "dpi_estimate": None,
                "physical_size_source": None,
                "samples": 0,
                "flags": [],
            }

        # ---- eligibility（需求 7.1）
        el = evaluate_eligibility(
            PrecheckInput(
                book_type=rec.book_type,
                readable=True,
                needs_password=False,
                has_signature=handle.has_signature,
                toc_validity=summary.toc_validity,
                toc_structure_present=summary.structure_present.to_json(),
                has_page_toc_links=rec.has_page_toc_links,
                signature_field_present=sig_info.get("has_signature_field"),
            )
        )
        rec.eligibility = el.to_json()

        # ---- tags（需求 6.6：稳定机器代码，自动标签与用户标签分离）
        tags = set(verdict.flags)
        if summary.has_builtin_toc is Tristate.TRUE:
            tags.add("has_builtin_toc")
        if rec.has_page_toc_links:
            tags.add("has_page_toc_links")
        if summary.toc_validity == "broken":
            tags.add("existing_toc_broken")
            tags.add("needs_review")
        if rec.clarity and "low_resolution" in (rec.clarity.get("flags") or []):
            tags.add("low_resolution")
        if getattr(handle, "is_repaired", None):
            tags.add("repaired_on_open")
        if rec.encryption.get("text_extraction_allowed") is False:
            tags.add("restricted_permissions")
            tags.add("needs_review")
            rec.errors.append(
                {
                    "code": ErrorCode.PARSE_ERROR.code,
                    "message": "文档权限禁止提取文本，未对文本层下结论",
                    "recoverable": False,
                    "detail": {"permissions": rec.encryption.get("permissions")},
                }
            )
        unreadable_pages = [s.pdf_page for s in stats if not s.readable]
        if unreadable_pages:
            tags.add("page_parse_error")
            rec.errors.append(
                {
                    "code": ErrorCode.PARSE_ERROR.code,
                    "message": f"{len(unreadable_pages)} 个抽样页解析失败",
                    "recoverable": True,
                    "detail": {"pages": unreadable_pages[:20]},
                }
            )
        rec.tags_auto = sorted(tags)
        if verdict.needs_review or "needs_review" in tags:
            rec.review_status = "pending"
        return rec
    finally:
        handle.close()


# ------------------------------------------------------------------ 子进程入口


def classify_worker(payload: dict) -> dict:
    """`infra.parallel` 的任务函数：payload 与返回值均为可 pickle 的 dict。"""
    path = Path(payload["path"])
    options = ClassifyOptions(**payload["options"])
    return classify_pdf(path, options).to_json()


def run_header(*, roots: list[str], options: ClassifyOptions) -> dict:
    """报告头（工具与规格版本、能力声明、生效参数）。"""
    return {
        "schema_version": SCHEMA_VERSION,
        "scoring_version": SCORING_VERSION,
        "tool": {"name": "ebkit", "version": __version__, "component": "pdf_classifier"},
        "capabilities": CAPABILITIES,
        "roots": roots,
        "options": {
            "compute_hash": options.compute_hash,
            "include_page_stats": options.include_page_stats,
            "max_uniform_samples": options.max_uniform_samples,
            "head_pages": options.head_pages,
            "tail_pages": options.tail_pages,
            "collect_vector_stats": options.collect_vector_stats,
        },
        "thresholds": asdict(DEFAULT_THRESHOLDS),
    }
