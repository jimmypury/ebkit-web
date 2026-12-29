"""内置导航（PDF Outline / EPUB nav）的有效性归纳（需求 5.2、7.1）。

`has_builtin_toc` 的三态语义（需求 5.2）：
* 已确认存在有效内置导航            → true
* 成功检查且确实没有有效导航        → false
* 检查失败（无法解析等）            → null（Tristate.UNKNOWN）

`toc_validity`：至少一个有效内部目标才算 `valid`；部分有效为 `partial`；
有结构但全部失效为 `broken`；完全没有结构为 `absent`；检查失败为 `unknown`。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .enums import TocValidity, Tristate


@dataclass(frozen=True, slots=True)
class OutlineItem:
    """扁平化的导航条目（页码 1-based；无法解析目标时 pdf_page=None）。"""

    level: int
    title: str
    pdf_page: int | None
    target_kind: str  # internal_page / uri / launch / named / none / unknown
    raw_target: str | None = None

    @property
    def is_valid_internal(self) -> bool:
        return self.target_kind == "internal_page" and self.pdf_page is not None


@dataclass(frozen=True, slots=True)
class OutlineSummary:
    checked: bool
    items_total: int
    valid_targets: int
    invalid_targets: int
    external_targets: int
    max_level: int
    empty_titles: int
    out_of_range_targets: int
    toc_validity: str
    has_builtin_toc: Tristate
    structure_present: Tristate
    sample_titles: tuple[str, ...] = field(default_factory=tuple)

    def to_json(self) -> dict:
        return {
            "checked": self.checked,
            "items_total": self.items_total,
            "valid_targets": self.valid_targets,
            "invalid_targets": self.invalid_targets,
            "external_targets": self.external_targets,
            "out_of_range_targets": self.out_of_range_targets,
            "empty_titles": self.empty_titles,
            "max_level": self.max_level,
            "toc_validity": self.toc_validity,
            "has_builtin_toc": self.has_builtin_toc.to_json(),
            "toc_structure_present": self.structure_present.to_json(),
            "sample_titles": list(self.sample_titles),
        }


def summarize_outline(
    items: list[OutlineItem] | None,
    page_count: int | None,
    *,
    checked: bool = True,
    sample_size: int = 5,
) -> OutlineSummary:
    """把导航条目归纳为 `toc_validity` 与三态 `has_builtin_toc`。

    `items is None` 或 `checked=False` 表示检查失败 → 全部三态为 UNKNOWN。
    """
    if not checked or items is None:
        return OutlineSummary(
            checked=False,
            items_total=0,
            valid_targets=0,
            invalid_targets=0,
            external_targets=0,
            max_level=0,
            empty_titles=0,
            out_of_range_targets=0,
            toc_validity=TocValidity.UNKNOWN.value,
            has_builtin_toc=Tristate.UNKNOWN,
            structure_present=Tristate.UNKNOWN,
        )

    total = len(items)
    if total == 0:
        return OutlineSummary(
            checked=True,
            items_total=0,
            valid_targets=0,
            invalid_targets=0,
            external_targets=0,
            max_level=0,
            empty_titles=0,
            out_of_range_targets=0,
            toc_validity=TocValidity.ABSENT.value,
            has_builtin_toc=Tristate.FALSE,
            structure_present=Tristate.FALSE,
        )

    valid = 0
    invalid = 0
    external = 0
    out_of_range = 0
    empty_titles = 0
    max_level = 0
    for it in items:
        max_level = max(max_level, it.level)
        if not it.title.strip():
            empty_titles += 1
        if it.target_kind in ("uri", "launch"):
            external += 1
            invalid += 1
            continue
        if it.pdf_page is None:
            invalid += 1
            continue
        if page_count is not None and not (1 <= it.pdf_page <= page_count):
            out_of_range += 1
            invalid += 1
            continue
        valid += 1

    if valid == 0:
        validity = TocValidity.BROKEN.value
        has_toc = Tristate.FALSE  # 结构存在但没有任何可用目标 → 不算“有有效导航”
    elif invalid == 0:
        validity = TocValidity.VALID.value
        has_toc = Tristate.TRUE
    else:
        validity = TocValidity.PARTIAL.value
        has_toc = Tristate.TRUE

    samples = tuple(
        it.title.strip()[:60] for it in items[:sample_size] if it.title.strip()
    )
    return OutlineSummary(
        checked=True,
        items_total=total,
        valid_targets=valid,
        invalid_targets=invalid,
        external_targets=external,
        max_level=max_level,
        empty_titles=empty_titles,
        out_of_range_targets=out_of_range,
        toc_validity=validity,
        has_builtin_toc=has_toc,
        structure_present=Tristate.TRUE,
        sample_titles=samples,
    )
