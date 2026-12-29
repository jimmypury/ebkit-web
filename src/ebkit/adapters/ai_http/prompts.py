"""提示词模板（`prompt_version` 进缓存键，规格 ALG-18、M-08）。

写作原则直接对应硬约束：
* 不许编造：无证据宁可留空（G-02、需求 7.4「AI 只能恢复有证据的字词」）；
* 未知用 null，不用空串或 0（G-03）；
* 允许多候选，证据不足时不要二选一（M-06）；
* 每个字段必须给出 `evidence.quote` —— 逐字取自页面，供程序回验（防幻觉闸门）。
"""

from __future__ import annotations

PROMPT_VERSION = "1"

SYSTEM_BASE = (
    "你是图书编目与版面识别助手，为一个只读的电子书元数据工具服务。"
    "铁律：\n"
    "1) 只报告页面上真实可见的内容；看不清或没有的，一律填 null，不要推测、不要补全常识；\n"
    "2) 每个抽取出的字段必须给出 evidence.quote —— 从该页原文逐字复制的片段，"
    "程序会回到该页核对，找不到就会丢弃该字段；\n"
    "3) 证据不足时可以给多个候选，不要强行二选一；\n"
    "4) 不要输出任何解释性文字，只输出要求的 JSON。\n"
    "5) **以图片为准**：随附的「已有文本层」是机器 OCR 的产物，可能有错字、缺字、"
    "全角半角混乱、数字被误认（0/O、1/l、5/S 等）。它只是线索，不是标准答案。"
    "凡图片与该文本层不一致，一律以你从图片上看到的为准；"
    "并在 notes 里写明不一致之处（例如「文本层写 six出，图上实为 sixth」）。"
)

OCR_PAGE_PROMPT = (
    "请把这一页的全部文字按阅读顺序转录出来。\n"
    "要求：\n"
    "- 保留原有换行与段落分隔；多栏版面按「先左栏后右栏」输出；\n"
    "- 保留数字、标点、连字符原样，不要纠正原文错误；\n"
    "- 竖排或旋转文字按其正确阅读方向转录，并在 orientation_degrees 中说明旋转角度；\n"
    "- 无法辨认的区域不要猜测，在 unreadable_regions 中用简短描述列出；\n"
    "- 若整页无文字，text 填空字符串并把 is_blank 置为 true。"
)

PAGE_CLASSIFY_PROMPT = (
    "判断每张图分别属于书里的哪种页面角色。\n"
    "role 取值含义：\n"
    "- cover 封面 / back_cover 封底\n"
    "- title_page 书名页（只有书名、作者、出版社，无版权信息）\n"
    "- copyright 版权页（含出版社、版次、印次、ISBN、定价等出版信息）\n"
    "- cip 含「图书在版编目（CIP）数据」区块的页\n"
    "- toc 目录页（条目 + 页码）\n"
    "- body 正文 / blank 空白页 / unknown 无法判断\n"
    "同一页可能同时是 copyright 与 cip，此时选信息更关键的 cip。\n"
    "signals 里列出你据以判断的页面文字线索。"
)

COPYRIGHT_FIELDS_PROMPT = (
    "从这些页面（通常是版权页、CIP 页、书名页、封面）中抽取书目字段。\n"
    "特别注意以下容易出错的地方：\n"
    "- ISBN：一页上可能同时出现本版 ISBN、原版（外文版）ISBN、全套 ISBN、"
    "精装/平装/电子版 ISBN。请逐个列入 identifiers，并用 role 标明归属，"
    "role_signal 写出判断依据的原文（如「原书号」「全套」「精装」）。"
    "判断不了就用 role=unknown，不要猜。\n"
    "- 出版日期：只有年份时 precision 填 year，不要补成 1 月 1 日；"
    "版次/印次/印刷日期与出版日期分开填。\n"
    "- 定价：只有语义明确是「定价 / 定價 / List price」时 kind 才填 list_price；"
    "书店售价、二手价、折扣价一律不要作为定价。金额用十进制字符串，币种未知填 null。\n"
    "- CIP：cip_raw 填 CIP 区块原文，cip_number 填完整核字号（保留年度与序号）。"
    "不要用出版年当作 CIP 年度。\n"
    "- 作者与译者、编者要分别用 contributors 的 role 区分，不要合并成一个字符串。\n"
    "- **出版社(publisher)与出版日期(publish_date)必须尽力抽取**，它们几乎总印在版权页上，"
    "常见位置是「出版发行」「出版」「XX出版社」所在行，或页脚的社名；"
    "英文书看 Published by / 出版社名 / 版权行。CIP 数据块的第三行通常也写着"
    "「书名 / 作者. — 城市：出版社，年份」，可从中取出版社与年份。"
    "只要页面上能看到，就填上并给出包含它的那一整行作为 evidence.quote；"
    "确实看不到才填 null。\n"
    "- evidence.quote 可以是包含该值的一整行文字，不必只截取值本身，"
    "这样更容易被程序核对通过。\n"
    "- 任何证据不足的字段：填 null 并把字段名写进 unresolved 数组。"
)

TASK_PROMPTS: dict[str, str] = {
    "ocr_page": OCR_PAGE_PROMPT,
    "page_classify": PAGE_CLASSIFY_PROMPT,
    "copyright_fields": COPYRIGHT_FIELDS_PROMPT,
}


def prompt_for(task: str) -> str:
    if task not in TASK_PROMPTS:
        raise KeyError(f"任务 {task!r} 尚无提示词模板，可用：{sorted(TASK_PROMPTS)}")
    return TASK_PROMPTS[task]


def system_for(task: str) -> str:
    return SYSTEM_BASE
