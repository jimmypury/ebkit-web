"""版权页出版信息的本地抽取（需求 6.2「本地优先」、6.4.5 CIP）。

为什么要本地做：实测视觉模型**看到了**页面上的「机械工业出版社」却仍把
`publisher` 填成 null（自报 unresolved 为空，即它认为自己给全了）。中文版权页的
出版社名、版次、印次、定价格式高度规整，正则的可靠性与成本都优于模型；模型应
用在版式理解与版本归属这类正则做不到的地方。

保持同样的证据纪律：每个值都带「所在页 + 匹配到的整行」作为证据，来源记
`page_evidence`，并在文本来自 OCR 层时降低置信度（用户指出 OCR 可能有错）。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

#: 出版机构名：中文社名结尾词表（避免把「出版发行」这类词当成社名）
#: 社名后缀。定位后缀再反向取名，比纯正则可靠：
#: 纯汉字相邻时正则无法判断名字从哪个字开始（实测 `多人民邮电出版社`、
#: `本书由清华大学出版社` 都会把前缀并进社名）。
_PUBLISHER_SUFFIX = re.compile(
    r"(大学出版社|人民出版社|出版社|出版集团|出版公司|书店|书局|出版中心|音像出版社)"
)

#: 反向扫描的停止字：这些字不可能出现在社名内部的起始位置
_NAME_STOP_CHARS = set("由本书及与和在于者著编译多社自从给向为对把被让使即或按据经上下前后左右年月日版次印刷价格定共全第")


def publisher_name_before(text: str, suffix_start: int, suffix: str, *, max_len: int = 8) -> str | None:
    """从社名后缀往前取名字。

    规则：最多回看 `max_len` 个汉字，遇到停止字/非汉字即止；
    去掉尾随的括号内容。返回 None 表示没取到合理的名字。
    """
    i = suffix_start - 1
    chars: list[str] = []
    while i >= 0 and len(chars) < max_len:
        ch = text[i]
        if not ("\u4e00" <= ch <= "\u9fff"):
            break
        if ch in _NAME_STOP_CHARS:
            break
        chars.append(ch)
        i -= 1
    head = "".join(reversed(chars))
    name = head + suffix
    # 「出版社」三字本身不构成社名；至少要有 2 个字的前缀
    if len(head) < 2:
        return None
    return name
_PUBLISHER_EN = re.compile(
    r"(?:Published by|Publisher[:：]?)\s*([A-Z][A-Za-z&.,'\- ]{3,60})"
)
#: CIP 著录行：`书名 / 作者. — 北京：机械工业出版社，2011.6`
_CIP_IMPRINT = re.compile(
    r"[—–-]\s*([\u4e00-\u9fff]{2,8})\s*[：:]\s*"
    r"([\u4e00-\u9fff（）()·]{2,20}(?:出版社|出版集团|书店|书局))\s*[，,]\s*"
    r"(\d{4})(?:\s*[.．]\s*(\d{1,2}))?"
)
_EDITION_DATE = re.compile(
    r"(\d{4})\s*年\s*(\d{1,2})?\s*月?\s*第\s*([0-9一二三四五六七八九十]+)\s*版"
)
_PRINTING_DATE = re.compile(
    r"(\d{4})\s*年\s*(\d{1,2})?\s*月?\s*第\s*([0-9一二三四五六七八九十]+)\s*次\s*印刷"
)
_PRICE = re.compile(r"定\s*[价價]\s*[:：]?\s*(?:人民币)?\s*([0-9]+(?:[.．][0-9]{1,2})?)\s*元")
_ISO_DATE_EN = re.compile(
    r"(?:First published|Copyright)\D{0,20}((?:19|20)\d{2})", re.IGNORECASE
)

_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8,
           "九": 9, "十": 10}


def _cn_int(text: str) -> int | None:
    if text.isdigit():
        return int(text)
    if text in _CN_NUM:
        return _CN_NUM[text]
    return None


@dataclass(frozen=True, slots=True)
class PubField:
    value: str
    page: int
    quote: str
    rule_id: str
    confidence: float
    extra: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "value": self.value,
            "page": self.page,
            "quote": self.quote,
            "rule_id": self.rule_id,
            "confidence": self.confidence,
            **self.extra,
        }


def _line_of(text: str, pos: int) -> str:
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    return text[start : end if end >= 0 else len(text)].strip()


def extract_publication_info(
    text: str, page: int, *, text_is_ocr: bool = False
) -> dict[str, PubField]:
    """从一页文本抽出版信息。返回 {字段名: PubField}，只包含真的抽到的字段。"""
    if not text:
        return {}
    norm = unicodedata.normalize("NFKC", text)
    base = 85.0 if text_is_ocr else 92.0  # OCR 层文本降权
    out: dict[str, PubField] = {}

    # CIP 著录行同时给出出版社与出版年月，是最可靠的一处
    m = _CIP_IMPRINT.search(norm)
    if m:
        year, month = m.group(3), m.group(4)
        out["publisher"] = PubField(
            m.group(2), page, _line_of(norm, m.start()), "PUB-CIP-01", base + 3
        )
        out["publish_date"] = PubField(
            f"{year}-{int(month):02d}" if month else year,
            page, _line_of(norm, m.start()), "PUB-CIP-02", base + 3,
            {"precision": "month" if month else "year", "raw": m.group(0).strip()},
        )
        out["publication_place"] = PubField(
            m.group(1), page, _line_of(norm, m.start()), "PUB-CIP-03", base
        )

    if "publisher" not in out:
        for mm in _PUBLISHER_SUFFIX.finditer(norm):
            name = publisher_name_before(norm, mm.start(), mm.group(1))
            if not name:
                continue
            out["publisher"] = PubField(
                name, page, _line_of(norm, mm.start()), "PUB-NAME-01", base
            )
            break
    if "publisher" not in out:
        mm = _PUBLISHER_EN.search(norm)
        if mm:
            out["publisher"] = PubField(
                mm.group(1).strip(" .,"), page, _line_of(norm, mm.start()),
                "PUB-NAME-EN-01", base - 5,
            )

    m = _EDITION_DATE.search(norm)
    if m:
        year, month, ed = m.group(1), m.group(2), _cn_int(m.group(3))
        if "publish_date" not in out:
            out["publish_date"] = PubField(
                f"{year}-{int(month):02d}" if month else year,
                page, _line_of(norm, m.start()), "PUB-EDITION-01", base,
                {"precision": "month" if month else "year", "raw": m.group(0).strip()},
            )
        if ed:
            out["edition"] = PubField(
                f"第{ed}版", page, _line_of(norm, m.start()), "PUB-EDITION-02", base
            )

    m = _PRINTING_DATE.search(norm)
    if m:
        year, month, pr = m.group(1), m.group(2), _cn_int(m.group(3))
        if pr:
            out["printing"] = PubField(
                f"第{pr}次印刷", page, _line_of(norm, m.start()), "PUB-PRINT-01", base
            )
        out["printing_date"] = PubField(
            f"{year}-{int(month):02d}" if month else year,
            page, _line_of(norm, m.start()), "PUB-PRINT-02", base,
            {"precision": "month" if month else "year"},
        )

    m = _PRICE.search(norm)
    if m:
        out["public_price"] = PubField(
            m.group(1), page, _line_of(norm, m.start()), "PUB-PRICE-01", base,
            {"currency": "CNY", "raw": m.group(0).strip()},
        )

    if "publish_date" not in out:
        m = _ISO_DATE_EN.search(norm)
        if m:
            out["publish_date"] = PubField(
                m.group(1), page, _line_of(norm, m.start()), "PUB-DATE-EN-01", base - 10,
                {"precision": "year", "raw": m.group(0).strip()},
            )
    return out


def merge_page_results(
    per_page: dict[int, dict[str, PubField]]
) -> dict[str, PubField]:
    """多页结果合并：同字段取置信度更高者；相同置信度取页号更小者（版权页通常在前）。"""
    best: dict[str, PubField] = {}
    for page in sorted(per_page):
        for name, fld in per_page[page].items():
            cur = best.get(name)
            if cur is None or fld.confidence > cur.confidence:
                best[name] = fld
    return best
