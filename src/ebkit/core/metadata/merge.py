"""字段级候选合并与来源记录（ARCH-04、需求 6.5「字段按证据独立选择」）。

规则：
* 按 `ProvenanceSource.rank` 取最高优先来源；
* 同优先级出现不同值 → `conflict=True`、`adopted=None`（保守合并，两值都留，生成复核项），
  绝不「后者覆盖前者」；
* 人工来源锁定字段后，自动来源只能追加候选，不能改 `adopted`（ARCH-05）；
* 任何被采纳的值都必须带证据引用，否则不予采纳（G-02）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..enums import ProvenanceSource


@dataclass(frozen=True, slots=True)
class FieldCandidate:
    field_name: str
    value: object
    source: ProvenanceSource
    provider: str | None = None
    confidence: float | None = None
    evidence_page: int | None = None
    evidence_quote: str | None = None
    evidence_verified: bool | None = None
    rule_id: str | None = None
    note: str | None = None

    @property
    def has_evidence(self) -> bool:
        if self.source is ProvenanceSource.HUMAN:
            return True
        if self.source is ProvenanceSource.FILE_METADATA:
            return True  # 文件内置元数据本身即来源，但优先级低
        return bool(self.evidence_quote) and self.evidence_verified is not False

    def to_json(self) -> dict:
        return {
            "value": self.value,
            "source": self.source.value,
            "provider": self.provider,
            "confidence": self.confidence,
            "evidence": {
                "page": self.evidence_page,
                "quote": self.evidence_quote,
                "verified": self.evidence_verified,
            },
            "rule_id": self.rule_id,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class FieldProvenance:
    field_name: str
    adopted: FieldCandidate | None
    candidates: tuple[FieldCandidate, ...]
    conflict: bool
    locked_by_human: bool
    reason: str

    @property
    def value(self):
        return self.adopted.value if self.adopted else None

    def to_json(self) -> dict:
        return {
            "field": self.field_name,
            "value": self.value,
            "adopted": self.adopted.to_json() if self.adopted else None,
            "candidates": [c.to_json() for c in self.candidates],
            "conflict": self.conflict,
            "locked_by_human": self.locked_by_human,
            "reason": self.reason,
        }


def _comparable(value: object) -> object:
    """把候选值化为可比较、可哈希的形式。

    字段值可能是列表（如 contributors）或字典，直接放进 set 会报
    unhashable；这里统一用规范 JSON 字符串做等值比较。
    """
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    if isinstance(value, (list, tuple, dict)):
        import json as _json

        return _json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return value


def merge_field(field_name: str, candidates: list[FieldCandidate]) -> FieldProvenance:
    """合并一个字段的全部候选。"""
    usable = [c for c in candidates if c.value not in (None, "", [])]
    if not usable:
        return FieldProvenance(field_name, None, tuple(candidates), False, False, "no_candidate")

    locked = any(c.source is ProvenanceSource.HUMAN for c in usable)
    with_evidence = [c for c in usable if c.has_evidence]
    dropped_no_evidence = len(usable) - len(with_evidence)
    if not with_evidence:
        return FieldProvenance(
            field_name, None, tuple(usable), False, locked,
            f"all_candidates_lack_evidence({dropped_no_evidence})",
        )

    best_rank = min(c.source.rank for c in with_evidence)
    top = [c for c in with_evidence if c.source.rank == best_rank]
    distinct = {_comparable(c.value) for c in top}
    if len(distinct) > 1:
        return FieldProvenance(
            field_name, None, tuple(usable), True, locked,
            f"conflict_within_source:{top[0].source.value}",
        )

    # 同值时取置信度最高者作为代表
    adopted = max(top, key=lambda c: (c.confidence if c.confidence is not None else -1))
    lower = [c for c in with_evidence if c.source.rank > best_rank]
    cross_conflict = any(_comparable(c.value) not in distinct for c in lower)
    reason = f"adopted_from:{adopted.source.value}"
    if dropped_no_evidence:
        reason += f";dropped_no_evidence={dropped_no_evidence}"
    if cross_conflict:
        reason += ";lower_priority_disagrees"
    return FieldProvenance(field_name, adopted, tuple(usable), cross_conflict, locked, reason)


@dataclass
class ProvenanceBook:
    """一本书的全部字段来源。"""

    fields: dict[str, list[FieldCandidate]] = field(default_factory=dict)

    def add(self, candidate: FieldCandidate) -> None:
        self.fields.setdefault(candidate.field_name, []).append(candidate)

    def merged(self) -> dict[str, FieldProvenance]:
        return {name: merge_field(name, cands) for name, cands in sorted(self.fields.items())}

    def values(self) -> dict[str, object]:
        return {name: prov.value for name, prov in self.merged().items()}

    def conflicts(self) -> list[str]:
        return sorted(name for name, prov in self.merged().items() if prov.conflict)

    def unresolved(self) -> list[str]:
        return sorted(
            name for name, prov in self.merged().items() if prov.adopted is None
        )

    def to_json(self) -> dict:
        return {name: prov.to_json() for name, prov in self.merged().items()}
