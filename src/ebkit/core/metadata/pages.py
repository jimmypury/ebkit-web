"""版权页/CIP 页定位与证据回验（需求 M-01、M-02、G-02）。

两个纯算法：

1. `score_metadata_pages`：在「前 N 页 + 后 M 页」里给每页打分，优先送识别的是
   版权页/CIP 页/书名页/封面。兼容版权页在书尾、CIP 跨页（M-02）。
2. `verify_quote`：把模型给出的 `evidence.quote` 回到该页文本里核对。核不上的字段
   一律丢弃 —— 这是防止模型编造 ISBN/书名的最后一道闸门（G-02）。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from ..enums import PageRole

#: 页角色关键词表：命中即加分。权重反映「该词对判定该角色的证据强度」。
ROLE_KEYWORDS: dict[PageRole, tuple[tuple[str, float], ...]] = {
    PageRole.CIP: (
        ("图书在版编目", 60.0),
        ("在版编目", 50.0),
        ("cip", 25.0),
        ("核字", 30.0),
        ("中图法分类号", 25.0),
        ("中图分类号", 25.0),
    ),
    PageRole.COPYRIGHT: (
        ("版权所有", 30.0),
        ("侵权必究", 30.0),
        ("出版发行", 35.0),
        ("印刷", 12.0),
        ("印次", 25.0),
        ("版次", 30.0),
        ("开本", 20.0),
        ("字数", 12.0),
        ("定价", 30.0),
        ("isbn", 40.0),
        ("责任编辑", 20.0),
        ("copyright", 25.0),
        ("all rights reserved", 25.0),
        ("library of congress", 30.0),
        ("first published", 20.0),
        ("printed in", 15.0),
    ),
    PageRole.TITLE_PAGE: (
        ("著", 6.0),
        ("编著", 8.0),
        ("主编", 8.0),
        ("译", 6.0),
        ("出版社", 12.0),
        ("university press", 10.0),
    ),
    PageRole.TOC: (
        ("目录", 40.0),
        ("目 录", 40.0),
        ("contents", 35.0),
        ("table of contents", 45.0),
    ),
}

_ISBN_HINT = re.compile(r"ISBN|97[89][\s\-]?\d", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class PageCandidate:
    pdf_page: int
    role: PageRole
    score: float
    signals: tuple[str, ...] = field(default_factory=tuple)
    text_chars: int = 0
    text_usable: bool = False

    def to_json(self) -> dict:
        return {
            "pdf_page": self.pdf_page,
            "role": self.role.value,
            "score": round(self.score, 1),
            "signals": list(self.signals),
            "text_chars": self.text_chars,
            "text_usable": self.text_usable,
        }


def plan_metadata_pages(
    page_count: int, *, front_pages: int = 20, back_pages: int = 5
) -> tuple[int, ...]:
    """待检查页范围（M-01：建议前 20 页 + 后 5 页）。"""
    if page_count <= 0:
        return ()
    front = list(range(1, min(front_pages, page_count) + 1))
    back = list(range(max(1, page_count - back_pages + 1), page_count + 1))
    return tuple(sorted(set(front + back)))


def score_page(pdf_page: int, text: str, *, page_count: int) -> PageCandidate:
    """按关键词给单页打分并归纳角色。文本为空时给 UNKNOWN + 0 分（留待渲染识别）。"""
    norm = unicodedata.normalize("NFKC", text or "").lower()
    chars = len((text or "").strip())
    if chars == 0:
        return PageCandidate(pdf_page, PageRole.UNKNOWN, 0.0, (), 0, False)

    best_role, best_score, signals = PageRole.UNKNOWN, 0.0, []
    for role, words in ROLE_KEYWORDS.items():
        score = 0.0
        hits: list[str] = []
        for word, weight in words:
            if word in norm:
                score += weight
                hits.append(word)
        # 位置先验：版权页与 CIP 通常在前 12 页或最后 3 页
        if role in (PageRole.COPYRIGHT, PageRole.CIP):
            if pdf_page <= 12 or pdf_page > page_count - 3:
                score *= 1.15
        if score > best_score:
            best_role, best_score, signals = role, score, hits

    if _ISBN_HINT.search(text or "") and best_role is PageRole.UNKNOWN:
        best_role, best_score, signals = PageRole.COPYRIGHT, 40.0, ["isbn_pattern"]

    return PageCandidate(
        pdf_page=pdf_page,
        role=best_role,
        score=best_score,
        signals=tuple(signals),
        text_chars=chars,
        text_usable=chars >= 40,
    )


def score_metadata_pages(
    page_texts: dict[int, str], *, page_count: int, top_k: int = 6
) -> list[PageCandidate]:
    """对候选页排序：得分高者优先送识别；同分按页号升序（可复现）。"""
    scored = [score_page(p, t, page_count=page_count) for p, t in sorted(page_texts.items())]
    ranked = sorted(scored, key=lambda c: (-c.score, c.pdf_page))
    return [c for c in ranked if c.score > 0][:top_k]


# ---------------------------------------------------------------- 证据回验

_WS = re.compile(r"\s+")


def _canon(text: str) -> str:
    """回验用的规范化：NFKC + 去全部空白 + 小写。

    只做这几步：不做同义替换、不做纠错。回验的意义在于「模型说的话确实在页面上」，
    放宽到语义层面就失去闸门作用了。
    """
    return _WS.sub("", unicodedata.normalize("NFKC", text or "")).lower()


def verify_quote(quote: str | None, page_text: str, *, min_chars: int = 2) -> bool:
    """`evidence.quote` 是否真的出自该页文本。"""
    if not quote or not page_text:
        return False
    q = _canon(quote)
    if len(q) < min_chars:
        return False
    return q in _canon(page_text)


@dataclass(frozen=True, slots=True)
class EvidenceCheck:
    verified: bool
    reason: str
    page: int | None = None
    tier: str = "none"  # exact | value_anchor | fuzzy_digit | none
    ocr_variant: str | None = None  # 页面 OCR 文本里最接近的数字串（若走模糊层）
    ocr_diff: int | None = None  # 与之相差几位

    @property
    def is_exact(self) -> bool:
        return self.tier == "exact"

    def to_json(self) -> dict:
        return {
            "verified": self.verified,
            "reason": self.reason,
            "page": self.page,
            "tier": self.tier,
            "ocr_variant": self.ocr_variant,
            "ocr_diff": self.ocr_diff,
        }


_ALNUM = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_DIGIT_RUN = re.compile(r"\d[\d\s\-‐-―_·．.]{7,20}\d")


def _value_key(text: str) -> str:
    """只保留数字、拉丁字母与汉字，用于「值锚定」比对。"""
    return _ALNUM.sub("", unicodedata.normalize("NFKC", str(text or "")).lower())


def verify_value_anchor(value: object, page_text: str, *, min_chars: int = 4) -> bool:
    """退一步的回验：**被声称的值本身**是否出现在该页。

    为什么需要这一级（真实语料驱动）：模型会把引文里的 OCR 错字顺手改正
    （实测把 ABBYY 的 `six出 edition` 写成 `sixth edition`、全角括号改半角），
    于是逐字比对失败，但号码/人名本身在页面上是实打实存在的。

    这一级只认「值出现在页面上」，因此依然拦得住编造：模型凭空造的书名或
    不存在的作者，其值在页面上找不到。
    """
    key = _value_key(value)
    if len(key) < min_chars:
        return False
    return key in _value_key(page_text)


def _digits(text: str) -> str:
    return re.sub(r"\D", "", unicodedata.normalize("NFKC", str(text or "")))


def fuzzy_digit_anchor(
    value: object, page_text: str, *, max_edits: int = 2
) -> tuple[bool, str | None, int]:
    """数字类值的模糊锚定：允许 OCR 把个别数字认错。

    返回 `(命中, 页面上最接近的数字串, 差异位数)`。

    **为什么必须有这一级**：PDF 里的文本层是机器 OCR 的产物，本身可能有错。
    如果只做严格比对，一旦 OCR 把 ISBN 的某位数字认错（0↔8、1↔7、5↔6 都很常见），
    模型从图片上读对的号码反而会被判为「编造」而丢弃 —— 用错误的证据去否决正确的读数。

    因此对数字类值放宽到「与页面上某个同长度数字串相差 ≤2 位」。注意这一级**不单独**
    构成采纳理由：调用方必须结合校验位（ISBN 的校验位与 OCR 无关，是独立证据）来判断
    到底该信谁，并把分歧记入复核。
    """
    target = _digits(value)
    if len(target) < 8:
        return False, None, -1
    best: tuple[int, str] | None = None
    for match in _DIGIT_RUN.finditer(page_text or ""):
        cand = _digits(match.group(0))
        if len(cand) != len(target):
            continue
        diff = sum(1 for a, b in zip(target, cand) if a != b)
        if best is None or diff < best[0]:
            best = (diff, cand)
    if best is None:
        return False, None, -1
    diff, cand = best
    return diff <= max_edits, cand, diff


def check_evidence(
    evidence: dict | None,
    page_texts: dict[int, str],
    *,
    allow_pages: set[int] | None = None,
    value: object = None,
    allow_fuzzy_digits: bool = False,
) -> EvidenceCheck:
    """校验一条 `{page, quote}` 证据。

    三种失败都必须区分（G-03）：没给证据、页码越界/不在送检页内、引文核不上。
    """
    if not isinstance(evidence, dict):
        return EvidenceCheck(False, "evidence_missing")
    page = evidence.get("page")
    quote = evidence.get("quote")
    if page is None or not isinstance(page, int):
        return EvidenceCheck(False, "evidence_page_missing")
    if allow_pages is not None and page not in allow_pages:
        return EvidenceCheck(False, "evidence_page_not_submitted", page)
    text = page_texts.get(page)
    if text is None:
        return EvidenceCheck(False, "evidence_page_text_unavailable", page)
    if quote and verify_quote(quote, text):
        return EvidenceCheck(True, "verified", page, tier="exact")
    # 二级：引文对不上时，退到「值本身是否在该页」
    if value is not None and verify_value_anchor(value, text):
        reason = (
            "verified_by_value_anchor"
            if quote
            else "verified_by_value_anchor_without_quote"
        )
        return EvidenceCheck(True, reason, page, tier="value_anchor")
    # 三级：数字类值允许与页面 OCR 文本相差个别位（OCR 本身可能认错数字）。
    # 只有调用方明确开启（且自身握有独立校验手段，如 ISBN 校验位）时才启用。
    if allow_fuzzy_digits and value is not None:
        hit, variant, diff = fuzzy_digit_anchor(value, text)
        if hit:
            return EvidenceCheck(
                True,
                f"verified_by_fuzzy_digits(diff={diff})",
                page,
                tier="fuzzy_digit",
                ocr_variant=variant,
                ocr_diff=diff,
            )
    if not quote:
        return EvidenceCheck(False, "evidence_quote_missing", page)
    return EvidenceCheck(False, "evidence_quote_not_found", page)
