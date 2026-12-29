"""清晰度评估（ALG-19 的可用信号子集，纯函数）。

本次实现只有两类可得信号：扫描页最大图像的像素尺寸、以及由 PDF CropBox
（真实物理尺寸，单位 pt）推得的 DPI。因此：

* `basis = "pixel_and_dpi"`：明确声明结论只基于这两类信号；模糊/倾斜/OCR
  质量未参与（需求 6.6 要求不得用分辨率证明完整性，也不得编造 DPI）。
* 拿不到可信物理尺寸时 `dpi_estimate = None`，绝不外推（需求 6.6）。
* 清晰度结论不得用于推断页面完整性；`completeness` 一律保持 `unknown`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median


@dataclass(frozen=True, slots=True)
class ClarityThresholds:
    good_short_edge_px: int = 1600
    risk_short_edge_px: int = 1000
    good_dpi: float = 200.0
    risk_dpi: float = 150.0


DEFAULT_CLARITY = ClarityThresholds()


@dataclass(frozen=True, slots=True)
class PageClaritySample:
    pdf_page: int
    short_edge_px: int | None
    page_short_edge_pt: float | None

    @property
    def dpi(self) -> float | None:
        if not self.short_edge_px or not self.page_short_edge_pt:
            return None
        if self.page_short_edge_pt <= 0:
            return None
        return self.short_edge_px / (self.page_short_edge_pt / 72.0)


@dataclass(frozen=True, slots=True)
class ClarityVerdict:
    verdict: str  # ok / risk / confirmed_bad / unknown
    basis: str
    median_short_edge_px: int | None
    dpi_estimate: float | None
    physical_size_source: str | None
    samples: int
    flags: tuple[str, ...] = field(default_factory=tuple)

    def to_json(self) -> dict:
        return {
            "verdict": self.verdict,
            "basis": self.basis,
            "median_short_edge_px": self.median_short_edge_px,
            "dpi_estimate": (
                None if self.dpi_estimate is None else round(self.dpi_estimate, 1)
            ),
            "physical_size_source": self.physical_size_source,
            "samples": self.samples,
            "flags": list(self.flags),
        }


def assess_clarity(
    samples: list[PageClaritySample],
    *,
    thresholds: ClarityThresholds = DEFAULT_CLARITY,
    physical_size_source: str | None = "pdf_cropbox",
) -> ClarityVerdict:
    px = [s.short_edge_px for s in samples if s.short_edge_px]
    dpis = [s.dpi for s in samples if s.dpi is not None]
    if not px:
        return ClarityVerdict(
            verdict="unknown",
            basis="no_image_samples",
            median_short_edge_px=None,
            dpi_estimate=None,
            physical_size_source=None,
            samples=0,
            flags=("clarity_unknown",),
        )

    med_px = int(median(px))
    med_dpi = float(median(dpis)) if dpis else None
    flags: list[str] = []

    px_ok = med_px >= thresholds.good_short_edge_px
    px_risk = med_px < thresholds.risk_short_edge_px
    dpi_ok = med_dpi is not None and med_dpi >= thresholds.good_dpi
    dpi_risk = med_dpi is not None and med_dpi < thresholds.risk_dpi

    if px_risk or dpi_risk:
        verdict = "risk"
        flags.append("low_resolution")
    elif px_ok and (med_dpi is None or dpi_ok):
        verdict = "ok"
    else:
        verdict = "risk"
        flags.append("clarity_borderline")

    return ClarityVerdict(
        verdict=verdict,
        basis="pixel_and_dpi" if med_dpi is not None else "pixel_only",
        median_short_edge_px=med_px,
        dpi_estimate=med_dpi,
        physical_size_source=physical_size_source if med_dpi is not None else None,
        samples=len(px),
        flags=tuple(flags),
    )
