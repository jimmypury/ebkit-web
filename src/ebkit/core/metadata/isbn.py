"""ISBN / CIP 规范化、校验与版本归属（ALG-07，需求 6.4）。

纯函数、无 I/O，同时服务两条路径：
* 文本层可用时的本地抽取（零成本，不调 AI）；
* 校验 AI 返回的标识符（模型给的号码必须过校验位 + 证据回验才可采纳）。

硬约束：
* 仅「长度像 ISBN」不足以通过（6.4.2）；
* OCR 混淆替换只生成候选，且校验位通过仍需页面证据，不得据此直接采纳（6.4.3）；
* ISBN-10 可转 13，但 979 前缀的 13 位没有对应 10 位（R5）；
* CIP 必须保留年度与序号，不得用出版年当 CIP 年度（6.4.5）；
* 多个有效 ISBN 且无法定夺首选时 `isbn=None` + 复核（6.4.6）。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field, replace

from ..enums import IdentifierRole

#: OCR 常见混淆映射（仅用于生成候选，ALG-07）
CONFUSION = {
    "O": "0", "o": "0", "D": "0", "Q": "0",
    "I": "1", "l": "1", "L": "1", "|": "1", "i": "1",
    "S": "5", "s": "5", "B": "8", "Z": "2",
    "G": "6", "T": "7", "A": "4", "b": "6",
}

MAX_CONFUSION_SUBSTITUTIONS = 2
MAX_CONFUSION_CANDIDATES = 64

#: 角色判定规则表（ISBN-ROLE-01..）：命中词 → 角色。按顺序匹配，先命中先生效。
ROLE_RULES: tuple[tuple[str, tuple[str, ...], IdentifierRole], ...] = (
    ("ISBN-ROLE-01", ("原书号", "原版书号", "原著isbn", "original isbn", "英文原版",
                      "原版isbn", "原书isbn"), IdentifierRole.ORIGINAL_EDITION),
    ("ISBN-ROLE-02", ("全套", "套装", "共 ", "全 ", "丛书号", "set isbn"), IdentifierRole.SET),
    ("ISBN-ROLE-03", ("精装",), IdentifierRole.HARDCOVER),
    ("ISBN-ROLE-04", ("平装", "简装"), IdentifierRole.PAPERBACK),
    ("ISBN-ROLE-05", ("电子版", "电子书", "ebook", "e-book", "pdf 版"), IdentifierRole.EBOOK),
    ("ISBN-ROLE-06", ("上册", "下册", "第一卷", "第二卷", "卷一", "卷二", "volume"),
     IdentifierRole.VOLUME),
    ("ISBN-ROLE-07", ("本书号", "中文版", "本版", "简体中文版"), IdentifierRole.CURRENT_EDITION),
)

_ISBN_SEPARATORS = re.compile(r"[\s\-‐-―_·．.]")
_ISBN_LABEL = re.compile(r"ISBN(?:\s*[-‐-―：:]?\s*(?:13|10))?\s*[:：]?\s*", re.IGNORECASE)
# 注意 `ISBN-13:` / `ISBN 10:` —— 标签里的 13/10 不能被当成号码的头两位
# （实测模型返回 "ISBN-13: 978- 0- 12- 801733-3" 时，旧正则把 "13" 吞进号码，
#  导致 14 位串、校验位判定失败，进而丢掉模型给出的版本归属线索）。
_ISBN_CANDIDATE = re.compile(
    r"(?:ISBN(?:[\s\-‐-―]?1[03])?[^0-9A-Za-z]{0,8})?"
    # 分隔符允许 0–2 个连续字符：实测存在 "978- 0- 12- 801733-3" 这种
    # 连字符+空格并排的写法（模型转写与部分版权页都会这样排）。
    r"((?:[0-9OoIlSsBZGTA|Dd][\s\-‐-―_·．.]{0,2}){9,16}[0-9Xx])",
)
_CIP = re.compile(
    r"(?:CIP\s*)?(?:数据\s*)?核字\s*[（(]?\s*(\d{4})\s*[）)]?\s*第?\s*([0-9]{4,8})\s*号?",
    re.IGNORECASE,
)
_CLC = re.compile(r"(?:中图(?:法)?分类号|中图分类号)?\s*[:：]?\s*([A-Z]{1,2}[0-9]{1,3}(?:\.[0-9A-Z]+)*)")


@dataclass(frozen=True, slots=True)
class IdentifierCandidate:
    kind: str  # isbn10 / isbn13 / cip
    raw: str
    normalized: str | None
    valid: bool | None  # 三态：True/False/None(无法判断)
    role: IdentifierRole
    role_signal: str | None = None
    rule_id: str | None = None
    confidence: float | None = None
    from_confusion_fix: bool = False
    from_ocr_layer: bool = False
    context: str | None = None

    def to_json(self) -> dict:
        return {
            "kind": self.kind,
            "raw": self.raw,
            "normalized": self.normalized,
            "valid": self.valid,
            "role": self.role.value,
            "role_signal": self.role_signal,
            "rule_id": self.rule_id,
            "confidence": self.confidence,
            "from_confusion_fix": self.from_confusion_fix,
            "from_ocr_layer": self.from_ocr_layer,
            "context": self.context,
        }


@dataclass(frozen=True, slots=True)
class CipCandidate:
    raw: str
    year: str | None
    serial: str | None
    normalized: str | None
    verified: bool | None  # 年度+序号齐全为 True；仅疑似为 None
    context: str | None = None

    def to_json(self) -> dict:
        return {
            "raw": self.raw,
            "year": self.year,
            "serial": self.serial,
            "normalized": self.normalized,
            "verified": self.verified,
            "context": self.context,
        }


# ---------------------------------------------------------------- 规范化与校验

def strip_isbn(raw: str) -> str:
    """NFKC（全角→半角）+ 去标签与分隔符，**保留大小写**。

    大小写必须保留：混淆映射是区分大小写的（`l`→1 而 `L` 也→1，但 `b`→6 与 `B`→8
    含义不同）。先 upper() 会把 `l` 变成 `L`、`b` 变成 `B`，混淆修正就失效了。
    """
    s = unicodedata.normalize("NFKC", raw)
    s = _ISBN_LABEL.sub("", s)
    return _ISBN_SEPARATORS.sub("", s)


def normalize_isbn(raw: str) -> str:
    """规范化到大写形态（校验位 X 需要大写）。"""
    return strip_isbn(raw).upper()


def isbn13_checksum_ok(digits: str) -> bool:
    if len(digits) != 13 or not digits.isdigit():
        return False
    total = sum((1 if i % 2 == 0 else 3) * int(c) for i, c in enumerate(digits))
    return total % 10 == 0


def isbn10_checksum_ok(value: str) -> bool:
    if not re.fullmatch(r"\d{9}[\dX]", value):
        return False
    total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(value))
    return total % 11 == 0


def isbn10_to_isbn13(value: str) -> str | None:
    """ISBN-10 → ISBN-13（加 978 前缀重算校验位）。"""
    if not isbn10_checksum_ok(value):
        return None
    core = "978" + value[:9]
    check = (10 - sum((1 if i % 2 == 0 else 3) * int(c) for i, c in enumerate(core)) % 10) % 10
    return core + str(check)


def isbn13_to_isbn10(value: str) -> str | None:
    """只有 978 前缀的 13 位才有对应 10 位；979 前缀返回 None（R5）。"""
    if not isbn13_checksum_ok(value) or not value.startswith("978"):
        return None
    core = value[3:12]
    total = sum((10 - i) * int(c) for i, c in enumerate(core))
    check = (11 - total % 11) % 11
    return core + ("X" if check == 10 else str(check))


def classify_isbn(normalized: str) -> tuple[str | None, bool | None]:
    """返回 (kind, valid)。长度不像 ISBN 时 kind=None。"""
    if len(normalized) == 13 and normalized.isdigit():
        return "isbn13", isbn13_checksum_ok(normalized)
    if len(normalized) == 10:
        return "isbn10", isbn10_checksum_ok(normalized)
    return None, None


def confusion_variants(normalized: str) -> list[str]:
    """生成 OCR 混淆修正候选（最多替换 2 个字符、总量上限 64）。"""
    positions = [i for i, ch in enumerate(normalized) if ch in CONFUSION]
    if not positions:
        return []
    out: list[str] = []
    # 单字符替换
    for i in positions:
        cand = normalized[:i] + CONFUSION[normalized[i]] + normalized[i + 1 :]
        if cand != normalized:
            out.append(cand)
    # 双字符替换
    if MAX_CONFUSION_SUBSTITUTIONS >= 2:
        for a_idx in range(len(positions)):
            for b_idx in range(a_idx + 1, len(positions)):
                if len(out) >= MAX_CONFUSION_CANDIDATES:
                    break
                i, j = positions[a_idx], positions[b_idx]
                chars = list(normalized)
                chars[i] = CONFUSION[normalized[i]]
                chars[j] = CONFUSION[normalized[j]]
                cand = "".join(chars)
                if cand != normalized:
                    out.append(cand)
    seen: set[str] = set()
    uniq = [c for c in out if not (c in seen or seen.add(c))]
    return uniq[:MAX_CONFUSION_CANDIDATES]


# ---------------------------------------------------------------- 角色判定

def detect_role(context: str) -> tuple[IdentifierRole, str | None, str | None]:
    """从号码周边文字判断版本归属，返回 (role, 命中词, 规则 ID)。"""
    low = unicodedata.normalize("NFKC", context or "").lower()
    for rule_id, words, role in ROLE_RULES:
        for word in words:
            if word.lower() in low:
                return role, word, rule_id
    return IdentifierRole.UNKNOWN, None, None


_HYPHEN_GROUPS = re.compile(r"\d[\s\-‐-―]\d")


def _isbn10_label_ok(raw: str, context: str) -> bool:
    """10 位候选是否有「它确实是 ISBN」的额外证据。"""
    ctx = unicodedata.normalize("NFKC", context or "").lower()
    if "isbn" in ctx:
        return True
    # 形如 0-321-92842-9 / 7 115 39059 2：带分组分隔符的十位数才可信
    return bool(_HYPHEN_GROUPS.search(raw)) and raw.count("-") + raw.count(" ") >= 2


def _context_window(text: str, start: int, end: int, width: int = 48) -> str:
    """取号码所在**行**作为上下文；本行没有角色线索时才向上看一行。

    为什么不能简单取字符窗口：版权页里多个 ISBN 往往逐行排列，
    ±48 字符会把下一行的「原书号」误算到上一行的号码上，导致角色判错。
    """
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end < 0:
        line_end = len(text)
    line = text[line_start:line_end]
    if _has_role_keyword(line):
        return line.strip()
    prev_start = text.rfind("\n", 0, max(0, line_start - 1)) + 1
    prev = text[prev_start : max(0, line_start - 1)]
    # 上一行只在其本身不含其它 ISBN 时才纳入，避免把别的号码的标签借过来
    if prev and not _ISBN_CANDIDATE.search(prev) and _has_role_keyword(prev):
        return (prev.strip() + " / " + line.strip())[: width * 3]
    return line.strip()


def _has_role_keyword(text: str) -> bool:
    low = unicodedata.normalize("NFKC", text or "").lower()
    return any(word.lower() in low for _, words, _ in ROLE_RULES for word in words)


# ---------------------------------------------------------------- 抽取

#: 来自 OCR 文本层的候选置信度上限。
#: PDF 里的文本层可能是机器 OCR 的产物，本身就可能认错字符；即使校验位碰巧通过，
#: 也不应与「原生文本层」同等对待（两位数字互换等错误是可以通过校验位的）。
OCR_LAYER_CONFIDENCE_CAP = 85.0


def extract_isbn_candidates(
    text: str, *, allow_confusion_fix: bool = True, text_is_ocr: bool = False
) -> list[IdentifierCandidate]:
    """从一段文本中抽取全部 ISBN 候选（含角色与上下文）。

    `text_is_ocr=True` 表示文本来自 OCR（PDF 自带的 OCR 层或本工具调用的 OCR），
    此时候选会被标 `from_ocr_layer` 并降低置信度上限。
    """
    if not text:
        return []
    results: list[IdentifierCandidate] = []
    seen: set[tuple[str, str]] = set()

    for match in _ISBN_CANDIDATE.finditer(text):
        raw = match.group(1).strip()
        stripped = strip_isbn(raw)  # 保留大小写用于混淆修正
        normalized = stripped.upper()
        context = _context_window(text, match.start(), match.end())
        role, signal, rule_id = detect_role(context)

        kind, valid = classify_isbn(normalized)
        shape_ok = len(normalized) in (10, 13)  # 长度像 ISBN（可能含被误认的字母）

        # 10 位候选需要额外证据：任意 10 位数字有约 1/11 概率偶然通过 ISBN-10 校验位，
        # 实测真实语料里订单号/电话号会被误抓。因此要求邻近出现 ISBN 标签，
        # 或原文带 ISBN 式分组连字符（需求 6.4.2「仅长度像 ISBN 不足以通过」）。
        if kind == "isbn10" and not _isbn10_label_ok(raw, context):
            continue

        if kind and valid:
            key = (kind, normalized)
            if key not in seen:
                seen.add(key)
                results.append(
                    IdentifierCandidate(
                        kind=kind, raw=raw, normalized=normalized, valid=True,
                        role=role, role_signal=signal, rule_id=rule_id,
                        confidence=(
                            OCR_LAYER_CONFIDENCE_CAP if text_is_ocr else 95.0
                        ),
                        from_ocr_layer=text_is_ocr,
                        context=context,
                    )
                )
            continue

        # 未通过校验：长度像 ISBN 就尝试混淆修正（O→0、l→1 等），并标注来源。
        # 注意不能用 `kind` 做闸门：`9787l2l...` 这类含字母的串 kind 为 None，
        # 恰恰是最需要修正的情形。
        if allow_confusion_fix and shape_ok:
            for variant_raw in confusion_variants(stripped):
                variant = variant_raw.upper()
                v_kind, v_valid = classify_isbn(variant)
                if v_kind and v_valid:
                    key = (v_kind, variant)
                    if key in seen:
                        break
                    seen.add(key)
                    results.append(
                        IdentifierCandidate(
                            kind=v_kind, raw=raw, normalized=variant, valid=True,
                            role=role, role_signal=signal, rule_id=rule_id,
                            # 需求 6.4.3：混淆修正的候选置信度封顶，且必须有页面证据才可采纳
                            confidence=60.0 if text_is_ocr else 70.0,
                            from_confusion_fix=True, from_ocr_layer=text_is_ocr,
                            context=context,
                        )
                    )
                    break
            else:
                if kind:  # 长度与形态都对但校验位不过 → 记为无效候选，供复核
                    results.append(
                        IdentifierCandidate(
                            kind=kind, raw=raw, normalized=normalized, valid=False,
                            role=role, role_signal=signal, rule_id=rule_id,
                            confidence=None, from_ocr_layer=text_is_ocr,
                            context=context,
                        )
                    )
    return results


def extract_cip(text: str) -> list[CipCandidate]:
    """抽取 CIP 核字号；只提取到疑似编号时 verified=None（6.4.5）。"""
    if not text:
        return []
    out: list[CipCandidate] = []
    for match in _CIP.finditer(text):
        year, serial = match.group(1), match.group(2)
        out.append(
            CipCandidate(
                raw=match.group(0).strip(),
                year=year,
                serial=serial,
                normalized=f"CIP核字({year})第{serial}号",
                verified=True,
                context=_context_window(text, match.start(), match.end()),
            )
        )
    if not out and re.search(r"在版编目|CIP\s*数据|核字", text, re.IGNORECASE):
        out.append(
            CipCandidate(
                raw="", year=None, serial=None, normalized=None, verified=None,
                context="检测到 CIP 区块但未能解析出完整核字号",
            )
        )
    return out


def extract_clc(text: str) -> list[str]:
    """中图分类号（CLC）。只在出现明确标签时抽取，避免误抓正文里的编号。"""
    if not text or not re.search(r"中图(?:法)?分类号", text):
        return []
    codes: list[str] = []
    for line in text.splitlines():
        if "中图" not in line:
            continue
        for m in _CLC.finditer(line):
            code = m.group(1)
            if code not in codes:
                codes.append(code)
    return codes


# ---------------------------------------------------------------- 首选 ISBN

@dataclass(frozen=True, slots=True)
class PreferredIsbn:
    isbn13: str | None
    isbn10: str | None
    reason: str
    ambiguous: bool
    candidates: tuple[IdentifierCandidate, ...] = field(default_factory=tuple)

    def to_json(self) -> dict:
        return {
            "isbn13": self.isbn13,
            "isbn10": self.isbn10,
            "reason": self.reason,
            "ambiguous": self.ambiguous,
            "candidates": [c.to_json() for c in self.candidates],
        }


#: 中国出版物的 ISBN 组号（978-7 / 979-7）
CN_GROUP_PREFIXES = ("9787", "9797")


def resolve_roles_by_group(
    candidates: list[IdentifierCandidate], *, has_cip: bool, languages: tuple[str, ...] = ()
) -> tuple[list[IdentifierCandidate], list[dict]]:
    """用「ISBN 组号 + CIP 存在性」交叉校验版本归属，返回 (修正后候选, 修正记录)。

    书目学事实（可判定，不是猜测）：
    * CIP 数据由中国版本图书馆核发，**只有在中国出版的图书才有**；
    * 因此存在 CIP ⇒ 本书是中国出版物 ⇒ 其「本版 ISBN」必然是 978-7/979-7 组号；
    * 同页出现的非 978-7 号码，不可能是这本中文版自己的书号。

    为什么需要这条：实测模型在同一页上把中文版与英文原版**都**标成
    `original_edition`（跨轮不稳定），若照搬会把本可确定的号码判成歧义。
    这里只做两件保守的事，且都留痕：
    1. 唯一的中国组号候选，若角色未知或被误标为原版，提升为 `current_edition`；
    2. 非中国组号却自称 `current_edition` 的，降为 `unknown`（不擅自断言它是原版）。
    """
    is_cn_publication = has_cip or any(str(x).lower().startswith("zh") for x in languages)
    if not is_cn_publication:
        return candidates, []

    valid13 = [
        c for c in candidates
        if c.valid and c.kind == "isbn13" and c.normalized
    ]
    cn = [c for c in valid13 if c.normalized.startswith(CN_GROUP_PREFIXES)]
    if len(cn) != 1:
        return candidates, []  # 不唯一就不动，交给复核

    target = cn[0].normalized
    fixes: list[dict] = []
    out: list[IdentifierCandidate] = []
    for c in candidates:
        if c.normalized == target and c.role is not IdentifierRole.CURRENT_EDITION:
            fixes.append({
                "normalized": c.normalized, "from_role": c.role.value,
                "to_role": IdentifierRole.CURRENT_EDITION.value,
                "rule_id": "ISBN-GROUP-CN-01",
                "reason": "存在 CIP（中国出版物）且此号为唯一 978-7 组号，判为本版",
            })
            out.append(replace(c, role=IdentifierRole.CURRENT_EDITION,
                               rule_id="ISBN-GROUP-CN-01"))
        elif (
            c.valid and c.kind == "isbn13" and c.normalized
            and not c.normalized.startswith(CN_GROUP_PREFIXES)
            and c.role is IdentifierRole.CURRENT_EDITION
        ):
            fixes.append({
                "normalized": c.normalized, "from_role": c.role.value,
                "to_role": IdentifierRole.UNKNOWN.value,
                "rule_id": "ISBN-GROUP-CN-02",
                "reason": "中国出版物的本版号不可能是非 978-7 组号，降为未知",
            })
            out.append(replace(c, role=IdentifierRole.UNKNOWN, rule_id="ISBN-GROUP-CN-02"))
        else:
            out.append(c)
    return out, fixes


def choose_preferred_isbn(candidates: list[IdentifierCandidate]) -> PreferredIsbn:
    """选首选 ISBN；歧义时返回 None + ambiguous=True（6.4.6，绝不猜）。"""
    valid = [c for c in candidates if c.valid and c.kind in ("isbn10", "isbn13")]
    if not valid:
        return PreferredIsbn(None, None, "no_valid_isbn", False, tuple(candidates))

    current = [c for c in valid if c.role is IdentifierRole.CURRENT_EDITION]
    pool = current
    reason = "role=current_edition"
    if not pool:
        # 排除明确不属于本版的角色后再看是否唯一
        excluded = {IdentifierRole.ORIGINAL_EDITION, IdentifierRole.SET}
        pool = [c for c in valid if c.role not in excluded]
        reason = "excluded_original_and_set"
    if not pool:
        return PreferredIsbn(None, None, "only_original_or_set_found", True, tuple(candidates))

    thirteens = sorted({c.normalized for c in pool if c.kind == "isbn13" and c.normalized})
    tens = sorted({c.normalized for c in pool if c.kind == "isbn10" and c.normalized})

    if len(thirteens) > 1:
        return PreferredIsbn(None, None, "multiple_isbn13_candidates", True, tuple(candidates))
    if not thirteens and len(tens) > 1:
        return PreferredIsbn(None, None, "multiple_isbn10_candidates", True, tuple(candidates))

    isbn13 = thirteens[0] if thirteens else (isbn10_to_isbn13(tens[0]) if tens else None)
    isbn10 = tens[0] if tens else (isbn13_to_isbn10(isbn13) if isbn13 else None)
    return PreferredIsbn(isbn13, isbn10, reason, False, tuple(candidates))
