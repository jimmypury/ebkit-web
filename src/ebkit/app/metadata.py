"""元数据抽取用例（规格 S5/S6/S7 的落地）。

降级链（先零成本、后花钱，见 M-01 与成本约束）：

```
文本层可用？ ──是──▶ 本地正则抽 ISBN/CIP/CLC ──▶ 够用就结束（不调 AI）
      │                                   └─ 字段不全且已配置 AI ──▶ 送 copyright_fields
      └─否（扫描件无文本层）──▶ 渲染候选页 ──▶ AI-OCR ──▶ 同上
```

三条不可让步的规则：
* AI 返回的每个字段都要用 `evidence.quote` 回到该页文本核对，核不上就丢弃（G-02）；
* 采纳的 ISBN 必须过校验位；混淆修正来的候选置信度封顶且必须有页面证据（6.4.3）；
* 未执行 / 失败 / 确认不存在必须区分：`no_identifier` 只在识别真的做过且没找到时用（6.4.8）。
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from ..core.enums import IdentifierRole, PageRole, ProvenanceSource
from ..core.errors import AiError, BudgetExceeded, EbkitError, ErrorCode
from ..core.metadata.isbn import (
    IdentifierCandidate,
    choose_preferred_isbn,
    extract_cip,
    extract_clc,
    extract_isbn_candidates,
    resolve_roles_by_group,
)
from ..core.metadata.merge import FieldCandidate, ProvenanceBook
from ..core.metadata.publication import extract_publication_info, merge_page_results
from ..core.metadata.pages import (
    PageCandidate,
    check_evidence,
    plan_metadata_pages,
    score_metadata_pages,
)
from ..core.models.recognition import CallBudget, ImagePayload, TokenUsage
from ..infra.aiconfig import AiConfig
from ..infra.hashing import fast_stat, file_resource_id, sha256_file, short_id

#: AI 抽取的字段虽由模型产出，但**必须**有页面证据，故来源记为 page_evidence（6.5 优先级）
AI_FIELD_SOURCE = ProvenanceSource.PAGE_EVIDENCE

SIMPLE_FIELDS = (
    "book_name", "subtitle", "original_title", "publisher", "publish_date",
    "edition", "printing", "printing_date", "series", "volume_title",
    "volume_number", "binding", "original_language", "cip_number", "cip_raw",
)


@dataclass
class MetadataOptions:
    front_pages: int = 20
    back_pages: int = 5
    max_ai_pages: int = 4
    max_ocr_pages: int = 6
    use_ai_fields: bool = True
    use_ai_ocr: bool = True
    include_page_texts: bool = False
    compute_hash: bool = True
    max_calls_per_book: int | None = None
    max_tokens_per_book: int | None = None


@dataclass
class MetadataRecord:
    path: str
    file_name: str
    cache_hit: bool = False
    # 内容身份：以文件字节的 SHA-256 为主键，路径与文件名不参与（ALG-05、需求 4.4）。
    # 这是把元数据对应到具体文件、并在改名/移动后仍能对上的唯一依据。
    resource_id: str | None = None
    sha256: str | None = None
    id_short: str | None = None
    identity_method: str = "not_computed"
    file_size: int | None = None
    fast_stat: dict | None = None
    page_count: int | None = None
    pages_examined: list[int] = field(default_factory=list)
    page_candidates: list[dict] = field(default_factory=list)
    text_layer_pages: list[int] = field(default_factory=list)
    ocr_layer_pages: list[int] = field(default_factory=list)  # 文本层疑似机器 OCR 产物
    ocr_pages: list[int] = field(default_factory=list)  # 本工具调用 OCR 得到的页
    ocr_conflicts: list[dict] = field(default_factory=list)  # 模型读数与 OCR 层不一致
    role_fixes: list[dict] = field(default_factory=list)  # 组号交叉校验对角色的修正
    ai_pages: list[int] = field(default_factory=list)

    fields: dict = field(default_factory=dict)
    provenance: dict = field(default_factory=dict)
    identifiers: list[dict] = field(default_factory=list)
    isbn: str | None = None
    isbn10: str | None = None
    isbn_status: str = "identifier_unresolved"
    isbn_reason: str | None = None
    cip: list[dict] = field(default_factory=list)
    public_price: dict | None = None
    clc_codes: list[str] = field(default_factory=list)

    unresolved: list[str] = field(default_factory=list)
    unresolved_by_model: list[str] = field(default_factory=list)  # 模型自报未决
    conflicts: list[str] = field(default_factory=list)
    rejected_evidence: list[dict] = field(default_factory=list)
    tags_auto: list[str] = field(default_factory=list)
    review_status: str = "not_needed"
    errors: list[dict] = field(default_factory=list)
    ai: dict = field(default_factory=dict)
    timings_ms: dict = field(default_factory=dict)
    page_texts: dict | None = None

    def to_json(self) -> dict:
        data = asdict(self)
        if self.page_texts is None:
            data.pop("page_texts", None)
        return data


def metadata_digest(options: MetadataOptions, ai: AiConfig) -> str:
    """只将摘要写入库。凭证值不参与计算，模型、路由和抽取参数参与。"""
    from .. import __version__
    from ..adapters.ai_http.prompts import PROMPT_VERSION
    from ..adapters.ai_http.schemas import SCHEMA_VERSION
    from ..infra.jsonio import canonical_dumps

    payload = {
        'pipeline': 1, 'version': __version__, 'prompt': PROMPT_VERSION,
        'schema': SCHEMA_VERSION, 'options': asdict(options), 'ai': asdict(ai),
    }
    return hashlib.sha256(canonical_dumps(payload, indent=None).encode()).hexdigest()


def _usage_json(usage: TokenUsage) -> dict:
    return usage.to_json()


def extract_metadata(
    path: Path,
    *,
    options: MetadataOptions | None = None,
    ai: AiConfig | None = None,
    reader: Any | None = None,
    lookup: Callable[[str, str], dict | None] | None = None,
    password: str | None = None,
) -> MetadataRecord:
    """对单个 PDF 抽取书目元数据。异常一律转成记录内错误项（G-08）。"""
    from ..adapters.pdf_pymupdf.reader import PyMuPdfReader

    options = options or MetadataOptions()
    ai = ai or AiConfig()
    p = Path(path)
    rec = MetadataRecord(path=str(p), file_name=p.name)
    budget = CallBudget(
        max_calls=options.max_calls_per_book
        if options.max_calls_per_book is not None
        else ai.budget.max_calls_per_book,
        max_tokens=options.max_tokens_per_book
        if options.max_tokens_per_book is not None
        else ai.budget.max_tokens_per_book,
    )
    usage_total = TokenUsage()
    # ---- 内容身份（先算：即使后续解析失败，也能把错误挂到确定的 sha256 上）
    try:
        fs = fast_stat(p)
        rec.file_size = fs.size
        rec.fast_stat = fs.to_json()
    except OSError as exc:
        rec.errors.append(
            {"code": ErrorCode.UNREADABLE_SOURCE.code, "message": f"stat 失败：{exc}",
             "recoverable": True}
        )
        rec.review_status = "pending"
        return rec
    if options.compute_hash:
        t_hash = time.monotonic()
        try:
            digest = sha256_file(p)
            rec.sha256 = digest
            rec.resource_id = file_resource_id(digest)
            rec.id_short = short_id(rec.resource_id)
            rec.identity_method = "sha256_full"
        except OSError as exc:
            rec.errors.append(
                {"code": ErrorCode.UNREADABLE_SOURCE.code,
                 "message": f"读取文件计算 hash 失败：{exc}", "recoverable": True}
            )
        rec.timings_ms["hash"] = int((time.monotonic() - t_hash) * 1000)

    if lookup and rec.resource_id and rec.sha256:
        cached = lookup(rec.resource_id, rec.sha256)
        if cached is not None:
            # 复用原始抽取证据，但本次路径、计时和 API 用量独立统计。
            cached.update(path=rec.path, file_name=rec.file_name, fast_stat=rec.fast_stat,
                          timings_ms=rec.timings_ms, cache_hit=True)
            cached['ai'] = {'copyright_fields': {'status': 'cached'},
                            'budget': {'calls_used': 0, 'tokens_used': 0, 'cache_hits': 1},
                            'usage_total': {}}
            return MetadataRecord(**cached)

    rdr = reader or PyMuPdfReader()

    try:
        handle = rdr.open(p, password)
    except EbkitError as exc:
        rec.errors.append(exc.to_json())
        rec.review_status = "pending"
        rec.tags_auto = ["parse_error", "needs_review"]
        return rec

    try:
        rec.page_count = handle.page_count
        if handle.needs_password:
            rec.errors.append(
                {
                    "code": ErrorCode.PASSWORD_REQUIRED.code,
                    "message": "PDF 已加密且未提供口令，未执行元数据抽取",
                    "recoverable": True,
                }
            )
            rec.review_status = "pending"
            rec.tags_auto = ["encrypted", "needs_review"]
            return rec

        # ---------------- S5：文件内置元数据（低优先级候选）
        prov = ProvenanceBook()
        info = handle.info_dict() or {}
        _add_file_metadata_candidates(prov, info, rec)

        # ---------------- 页面文本（零成本）
        t0 = time.monotonic()
        pages = plan_metadata_pages(
            rec.page_count or 0, front_pages=options.front_pages, back_pages=options.back_pages
        )
        rec.pages_examined = list(pages)
        page_texts: dict[int, str] = {}
        for pno in pages:
            text = handle.page_text(pno)
            page_texts[pno] = text
            if len(text.strip()) >= 40:
                rec.text_layer_pages.append(pno)
        rec.timings_ms["text_layer"] = int((time.monotonic() - t0) * 1000)

        candidates = score_metadata_pages(page_texts, page_count=rec.page_count or 0)
        rec.page_candidates = [c.to_json() for c in candidates]

        # 判定候选页的文本是否来自 OCR：整页图像 + 有文本 = PDF 自带 OCR 层。
        # 这类文本可能有错字/误认数字，后续抽取要降权（用户明确指出的风险）。
        for cand in candidates:
            try:
                st = handle.page_shape_stats(cand.pdf_page)
            except Exception:
                continue
            if (
                st.readable
                and (st.text_chars or 0) > 0
                and max(
                    st.largest_image_cover_ratio or 0.0, st.img_cover_ratio or 0.0
                )
                >= 0.85
            ):
                rec.ocr_layer_pages.append(cand.pdf_page)

        # ---------------- S6：需要时才 OCR（扫描件无文本层）
        ocr_engine = None
        if options.use_ai_ocr:
            from ..adapters.ocr_ai import build_ai_ocr

            ocr_engine = build_ai_ocr(ai)
        if ocr_engine is not None:
            targets = _ocr_targets(pages, page_texts, candidates, options.max_ocr_pages)
            t0 = time.monotonic()
            for pno in targets:
                try:
                    image = handle.render(
                        pno,
                        dpi=ocr_engine._model.provider.image.render_dpi,
                        grayscale=ocr_engine._model.provider.image.grayscale,
                        image_format=ocr_engine._model.provider.image.image_format,
                        max_pixels=ocr_engine._model.provider.image.max_pixels_per_page,
                        max_long_edge_px=ocr_engine._model.provider.image.max_long_edge_px,
                        jpeg_quality=ocr_engine._model.provider.image.jpeg_quality,
                    )
                    result = ocr_engine.recognize(image, budget=budget)
                except (AiError, BudgetExceeded) as exc:
                    rec.errors.append(exc.to_json())
                    break
                if result.usage:
                    usage_total = usage_total.merged(result.usage)
                if result.text.strip():
                    page_texts[pno] = result.text
                    rec.ocr_pages.append(pno)
            rec.timings_ms["ocr"] = int((time.monotonic() - t0) * 1000)
            if rec.ocr_pages:
                candidates = score_metadata_pages(page_texts, page_count=rec.page_count or 0)
                rec.page_candidates = [c.to_json() for c in candidates]

        # ---------------- S7：本地抽取标识符（不依赖 AI）
        t0 = time.monotonic()
        identifiers: list[IdentifierCandidate] = []
        ocr_sourced = set(rec.ocr_layer_pages) | set(rec.ocr_pages)
        for pno, text in sorted(page_texts.items()):
            for cand in extract_isbn_candidates(text, text_is_ocr=pno in ocr_sourced):
                identifiers.append(cand)
                rec.identifiers.append({**cand.to_json(), "page": pno})
            for cip in extract_cip(text):
                if cip.normalized or cip.verified is None:
                    rec.cip.append({**cip.to_json(), "page": pno})
            for code in extract_clc(text):
                if code not in rec.clc_codes:
                    rec.clc_codes.append(code)
        # 本地出版信息（出版社/版次/印次/定价/出版年月）—— 正则比模型可靠且零成本：
        # 实测模型看到「机械工业出版社」仍返回 null，故这类规整字段以本地为主。
        pub_per_page: dict[int, dict] = {}
        for pno, text in sorted(page_texts.items()):
            got = extract_publication_info(text, pno, text_is_ocr=pno in ocr_sourced)
            if got:
                pub_per_page[pno] = got
        for name, fld in merge_page_results(pub_per_page).items():
            if name == "public_price":
                rec.public_price = {
                    "amount": fld.value, "currency": fld.extra.get("currency"),
                    "raw": fld.extra.get("raw"), "page": fld.page,
                }
                continue
            _add(
                prov, name, fld.value, ProvenanceSource.PAGE_EVIDENCE,
                page=fld.page, quote=fld.quote, verified=True,
                confidence=fld.confidence, rule_id=fld.rule_id,
                provider="local_regex",
            )
            if name == "publish_date" and fld.extra.get("precision"):
                _add(prov, "publish_date_precision", fld.extra["precision"],
                     ProvenanceSource.PAGE_EVIDENCE, page=fld.page, quote=fld.quote,
                     verified=True, confidence=fld.confidence, rule_id=fld.rule_id,
                     provider="local_regex")

        preferred = choose_preferred_isbn(identifiers)
        rec.isbn, rec.isbn10 = preferred.isbn13, preferred.isbn10
        rec.isbn_reason = preferred.reason
        rec.timings_ms["local_extract"] = int((time.monotonic() - t0) * 1000)

        if rec.cip:
            _add(prov, "cip_number", rec.cip[0].get("normalized"), ProvenanceSource.PAGE_EVIDENCE,
                 page=rec.cip[0].get("page"), quote=rec.cip[0].get("raw"), verified=True,
                 confidence=90.0, rule_id="ALG-07-CIP")

        # ---------------- S6b：AI 结构化字段（可选）
        if options.use_ai_fields:
            ai_roles = _run_ai_fields(
                handle, ai, options, rec, prov, page_texts, candidates, budget
            )
            if ai_roles:
                # 用模型（已回验）的版本归属重新判定首选 ISBN：
                # 本地正则只能看到「同页两个有效 13 位号」，判不出哪个是本版；
                # 模型能读出「原书号 / 全套 / 精装」这类语义线索。
                relabeled = [
                    replace(
                        c,
                        role=IdentifierRole(ai_roles[c.normalized][0]),
                        role_signal=ai_roles[c.normalized][1] or c.role_signal,
                        rule_id="AI-ROLE-01",
                    )
                    if c.normalized in ai_roles and c.role is IdentifierRole.UNKNOWN
                    else c
                    for c in identifiers
                ]
                # 组号交叉校验：有 CIP ⇒ 中国出版物 ⇒ 本版号必为 978-7 组号。
                # 用于纠正模型把中文版误标为「原版」这类矛盾（实测存在，且跨轮不稳定）。
                relabeled, fixes = resolve_roles_by_group(
                    relabeled, has_cip=bool(rec.cip)
                )
                if fixes:
                    rec.role_fixes.extend(fixes)
                repref = choose_preferred_isbn(relabeled)
                if repref.isbn13 and not preferred.isbn13:
                    rec.isbn, rec.isbn10 = repref.isbn13, repref.isbn10
                    rec.isbn_reason = (
                        f"{repref.reason}+ai_role"
                        + ("+isbn_group_crosscheck" if rec.role_fixes else "")
                    )
                    preferred = repref
                    for entry in rec.identifiers:
                        norm = entry.get("normalized")
                        if norm in ai_roles:
                            entry["role"] = ai_roles[norm][0]
                            entry["role_source"] = "ai_verified"

        # ---------------- 标识符状态（必须在 AI 阶段之后判定：
        # 只有此时 rejected_evidence 才包含被拒的标识符候选）
        rec.isbn_status = _isbn_status(
            rec, preferred_ambiguous=preferred.ambiguous, local_found=bool(identifiers)
        )

        # ---------------- 汇总
        merged = prov.merged()
        rec.provenance = {k: v.to_json() for k, v in merged.items()}
        rec.fields = {k: v.value for k, v in merged.items()}
        rec.conflicts = prov.conflicts()
        rec.unresolved = sorted(set(prov.unresolved()) | _missing_core_fields(prov))

        tags = set()
        if rec.isbn_status == "no_identifier":
            tags.add("no_identifier")
        elif rec.isbn_status in ("identifier_unresolved", "ambiguous"):
            tags.add("identifier_unresolved")
        if rec.cip:
            tags.add("has_cip")
        if rec.conflicts:
            tags.add("metadata_conflict")
        if rec.ocr_pages:
            tags.add("ocr_used")
        if rec.ocr_layer_pages:
            tags.add("ocr_text_layer")
        if rec.ocr_conflicts:
            tags.add("ocr_layer_conflict")
            tags.add("needs_review")
        if rec.role_fixes:
            tags.add("isbn_role_corrected")
        if rec.ai_pages:
            tags.add("ai_used")
        # 区分两类被拒来源：AI 给不出可回验证据（要人看）与本地垃圾值过滤（常规，不必复核）
        ai_rejected = [
            x for x in rec.rejected_evidence
            if str(x.get("source", "")).startswith("ai:") or x.get("field") == "identifiers"
        ]
        local_rejected = [x for x in rec.rejected_evidence if x not in ai_rejected]
        if ai_rejected:
            tags.add("ai_evidence_rejected")
        if local_rejected:
            # 例如 PDF Info 里的标题是扫描站 ID / 工具名，属预期过滤
            tags.add("file_metadata_rejected")
        if (
            rec.conflicts
            or rec.isbn_status in ("ambiguous", "identifier_unresolved")
            or ai_rejected
            or rec.ocr_conflicts
        ):
            tags.add("needs_review")
            rec.review_status = "pending"
        rec.tags_auto = sorted(tags)

        total = usage_total.merged(
            TokenUsage(**(rec.ai.get("usage") or {})) if rec.ai.get("usage") else TokenUsage()
        )
        rec.ai.setdefault("usage_total", _usage_json(total))
        rec.ai["budget"] = budget.to_json()
        if options.include_page_texts:
            rec.page_texts = {str(k): v for k, v in sorted(page_texts.items())}
        return rec
    finally:
        handle.close()


# ---------------------------------------------------------------- 内部工具

def _add(
    prov: ProvenanceBook,
    name: str,
    value: object,
    source: ProvenanceSource,
    *,
    page: int | None = None,
    quote: str | None = None,
    verified: bool | None = None,
    confidence: float | None = None,
    provider: str | None = None,
    rule_id: str | None = None,
    note: str | None = None,
) -> None:
    if value in (None, "", []):
        return
    prov.add(
        FieldCandidate(
            field_name=name,
            value=value,
            source=source,
            provider=provider,
            confidence=confidence,
            evidence_page=page,
            evidence_quote=quote,
            evidence_verified=verified,
            rule_id=rule_id,
            note=note,
        )
    )


def _add_file_metadata_candidates(prov: ProvenanceBook, info: dict, rec: MetadataRecord) -> None:
    """PDF Info 字典只能作为低可信候选，且要过垃圾值过滤（需求 6.2）。"""
    title = (info.get("title") or "").strip()
    author = (info.get("author") or "").strip()
    if title and not _is_junk_title(title):
        _add(prov, "book_name", title, ProvenanceSource.FILE_METADATA,
             confidence=40.0, note="pdf_info_dict")
    elif title:
        rec.rejected_evidence.append(
            {"field": "book_name", "value": title, "reason": "junk_title_from_pdf_info"}
        )
    if author and not _is_junk_title(author):
        _add(prov, "author_raw", author, ProvenanceSource.FILE_METADATA,
             confidence=35.0, note="pdf_info_dict")


_JUNK_TITLE_WORDS = (
    "untitled", "microsoft word", "document1", "scan", "pdg2pic", "abbyy",
    "acrobat", "calibre", "print", "未命名", "新建",
)


def _is_junk_title(value: str) -> bool:
    """扫描站 ID、工具名、纯数字都不是书名（需求 6.2）。"""
    v = value.strip().lower()
    if not v or len(v) < 2:
        return True
    if v.isdigit():
        return True
    if any(w in v for w in _JUNK_TITLE_WORDS):
        return True
    if v.endswith((".pdf", ".doc", ".docx", ".indd")):
        return True
    return False


def _ocr_targets(
    pages: tuple[int, ...],
    page_texts: dict[int, str],
    candidates: list[PageCandidate],
    limit: int,
) -> list[int]:
    """挑需要 OCR 的页：文本层不可用的优先，其次是靠前的页（版权页多在前部）。"""
    unusable = [p for p in pages if len((page_texts.get(p) or "").strip()) < 40]
    if not unusable:
        return []
    scored_pages = {c.pdf_page for c in candidates}
    ordered = sorted(unusable, key=lambda p: (p not in scored_pages, p))
    return ordered[:limit]


def _run_ai_fields(
    handle: Any,
    ai: AiConfig,
    options: MetadataOptions,
    rec: MetadataRecord,
    prov: ProvenanceBook,
    page_texts: dict[int, str],
    candidates: list[PageCandidate],
    budget: CallBudget,
) -> dict[str, tuple[str, str | None]]:
    from ..adapters.ai_http.client import build_vision_model

    model = build_vision_model(ai, "copyright_fields")
    if model is None:
        rec.ai.setdefault("copyright_fields", {"status": "not_configured"})
        return {}

    targets = [
        c.pdf_page
        for c in candidates
        if c.role in (PageRole.CIP, PageRole.COPYRIGHT, PageRole.TITLE_PAGE)
    ][: options.max_ai_pages]
    if not targets:
        targets = list(rec.pages_examined[: min(2, options.max_ai_pages)])
    if not targets:
        rec.ai.setdefault("copyright_fields", {"status": "no_candidate_page"})
        return {}

    img_cfg = model.provider.image
    images: list[ImagePayload] = []
    t0 = time.monotonic()
    for pno in targets:
        try:
            rendered = handle.render(
                pno,
                dpi=img_cfg.render_dpi,
                grayscale=img_cfg.grayscale,
                image_format=img_cfg.image_format,
                max_pixels=img_cfg.max_pixels_per_page,
                max_long_edge_px=img_cfg.max_long_edge_px,
                jpeg_quality=img_cfg.jpeg_quality,
            )
        except Exception as exc:  # 渲染失败不影响本地已得结果
            rec.errors.append(
                {"code": ErrorCode.PARSE_ERROR.code, "message": f"渲染第 {pno} 页失败：{exc}",
                 "recoverable": True}
            )
            continue
        images.append(
            ImagePayload(pno, rendered.data, f"image/{rendered.image_format}",
                         label=f"page-{pno:04d}")
        )
    if not images:
        rec.ai.setdefault("copyright_fields", {"status": "render_failed"})
        return {}

    context = "\n\n".join(
        f"[page {p}]\n{(page_texts.get(p) or '')[:1500]}" for p in targets
    ).strip()
    try:
        result = model.infer(
            "copyright_fields", images, budget=budget, text_context=context or None
        )
    except (AiError, BudgetExceeded) as exc:
        rec.errors.append(exc.to_json())
        rec.ai["copyright_fields"] = {"status": "failed", "code": exc.code.code}
        return {}

    rec.ai_pages = targets
    rec.ai["copyright_fields"] = {
        "status": "ok",
        **result.to_json(),
        "latency_ms": int((time.monotonic() - t0) * 1000),
    }
    rec.ai["usage"] = result.usage.to_json()
    return _ingest_ai_fields(
        result.data, page_texts, set(targets), prov, rec, model.provider.name
    )


def _ingest_ai_fields(
    data: dict,
    page_texts: dict[int, str],
    allow_pages: set[int],
    prov: ProvenanceBook,
    rec: MetadataRecord,
    provider: str,
) -> dict[str, tuple[str, str | None]]:
    """把模型输出并入 provenance —— 每个字段先过证据回验（G-02）。

    返回 {规范化 ISBN: (角色, 依据)}：模型给出的版本归属经回验后可用于消解
    「一页上多个有效 ISBN」的歧义（需求 6.4.6），这是本地正则做不到的部分。
    """
    ai_roles: dict[str, tuple[str, str | None]] = {}

    def take(name: str, node: Any, extra_note: str | None = None) -> None:
        if not isinstance(node, dict):
            return
        value = node.get("value")
        if value in (None, "", []):
            return
        check = check_evidence(
            node.get("evidence"), page_texts, allow_pages=allow_pages, value=value
        )
        if not check.verified:
            rec.rejected_evidence.append(
                {"field": name, "value": value, "reason": check.reason,
                 "page": check.page, "source": f"ai:{provider}"}
            )
            return
        conf = node.get("confidence")
        note = extra_note
        if not check.is_exact:
            # 二级回验（值锚定）：引文没能逐字对上，证据强度较弱，置信度封顶
            conf = min(conf if isinstance(conf, (int, float)) else 75.0, 75.0)
            note = ";".join(filter(None, [note, check.reason]))
        _add(
            prov, name, value, AI_FIELD_SOURCE,
            page=check.page,
            quote=(node.get("evidence") or {}).get("quote"),
            verified=True,
            confidence=conf,
            provider=f"ai:{provider}",
            rule_id="AI-COPYRIGHT-01",
            note=note,
        )

    for name in SIMPLE_FIELDS:
        take(name, data.get(name))

    date_node = data.get("publish_date")
    if isinstance(date_node, dict) and date_node.get("precision"):
        _add(prov, "publish_date_precision", date_node.get("precision"), AI_FIELD_SOURCE,
             page=(date_node.get("evidence") or {}).get("page"),
             quote=(date_node.get("evidence") or {}).get("quote"),
             verified=True, provider=f"ai:{provider}", rule_id="AI-COPYRIGHT-02")

    contributors: list[dict] = []
    for item in data.get("contributors") or []:
        if not isinstance(item, dict):
            continue
        check = check_evidence(
            item.get("evidence"), page_texts, allow_pages=allow_pages, value=item.get("name")
        )
        if not check.verified:
            rec.rejected_evidence.append(
                {"field": "contributors", "value": item.get("name"),
                 "reason": check.reason, "page": check.page, "source": f"ai:{provider}"}
            )
            continue
        contributors.append(
            {"name": item.get("name"), "name_raw": item.get("name_raw"),
             "role": item.get("role"), "page": check.page}
        )
    if contributors:
        _add(prov, "contributors", contributors, AI_FIELD_SOURCE,
             page=contributors[0]["page"], quote="contributors", verified=True,
             provider=f"ai:{provider}", rule_id="AI-COPYRIGHT-03")

    # 模型给的 ISBN 必须过本地校验位 + 证据回验，两道都过才作为候选
    for item in data.get("identifiers") or []:
        if not isinstance(item, dict):
            continue
        raw = item.get("raw") or ""
        local = extract_isbn_candidates(raw, allow_confusion_fix=False)
        valid = [c for c in local if c.valid]
        # 值锚定用规范化后的号码：模型常把引文里的 OCR 错字改正，但号码是一致的
        anchor = valid[0].normalized if valid else raw
        check = check_evidence(
            item.get("evidence"),
            page_texts,
            allow_pages=allow_pages,
            value=anchor,
            # 校验位是与 OCR 无关的独立证据：因此允许模型读数与 OCR 文本相差个别位，
            # 再由校验位来裁决该信谁（用户指出 OCR 层可能是错的）
            allow_fuzzy_digits=bool(valid),
        )
        entry = {
            "raw": raw,
            "kind": item.get("kind"),
            "role_model": item.get("role"),
            "role_signal": item.get("role_signal"),
            "page": check.page,
            "evidence_verified": check.verified,
            "checksum_ok": bool(valid),
            "source": f"ai:{provider}",
        }
        entry["evidence_tier"] = check.tier
        if check.tier == "fuzzy_digit" and check.ocr_variant:
            # 模型从图片读出的号码与文本层不一致，且模型的号码通过校验位、
            # 文本层的没通过 → 采信模型，但必须留痕并转人工确认
            ocr_ok = bool(
                [c for c in extract_isbn_candidates(check.ocr_variant,
                                                    allow_confusion_fix=False) if c.valid]
            )
            conflict = {
                "page": check.page,
                "model_value": valid[0].normalized if valid else raw,
                "ocr_layer_value": check.ocr_variant,
                "digit_diff": check.ocr_diff,
                "model_checksum_ok": bool(valid),
                "ocr_checksum_ok": ocr_ok,
                "decision": "prefer_model" if (valid and not ocr_ok) else "needs_human",
            }
            rec.ocr_conflicts.append(conflict)
            entry["ocr_conflict"] = conflict
        if check.verified and valid:
            entry["normalized"] = valid[0].normalized
            rec.identifiers.append(entry)
            role = item.get("role")
            if role and role != "unknown":
                ai_roles[valid[0].normalized] = (role, item.get("role_signal"))
        else:
            entry["rejected_reason"] = (
                check.reason if not check.verified else "checksum_failed"
            )
            rec.rejected_evidence.append({"field": "identifiers", **entry})

    for code in data.get("clc_codes") or []:
        if isinstance(code, str) and code not in rec.clc_codes:
            rec.clc_codes.append(code)

    for name in data.get("unresolved") or []:
        if isinstance(name, str) and name not in rec.unresolved_by_model:
            rec.unresolved_by_model.append(name)

    return ai_roles


def _isbn_status(rec: MetadataRecord, *, preferred_ambiguous: bool, local_found: bool) -> str:
    """区分四种状态（需求 6.4.8：不得把「未识别完成」写成「确认不存在」）。"""
    recognition_done = bool(rec.text_layer_pages or rec.ocr_pages)
    rejected_ids = any(x.get("field") == "identifiers" for x in rec.rejected_evidence)
    if rec.isbn:
        return "resolved"
    if preferred_ambiguous:
        return "ambiguous"
    if rejected_ids:
        # 页面上很可能确实印着标识符，只是校验位或证据没通过
        return "identifier_unresolved"
    if recognition_done and not local_found:
        return "no_identifier"
    return "identifier_unresolved"


_CORE_FIELDS = ("book_name", "publisher", "publish_date")


def _missing_core_fields(prov: ProvenanceBook) -> set[str]:
    merged = prov.merged()
    return {f for f in _CORE_FIELDS if f not in merged or merged[f].adopted is None}
