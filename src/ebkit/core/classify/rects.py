"""矩形并集面积——精确算法（坐标压缩 + 纵向区间合并）。

用途：计算页面上文本块并集面积与图像绘制区域并集面积（ALG-06 的
`text_area_ratio` / `img_cover_ratio`）。重叠区域只计一次，避免多图叠加
导致覆盖比 > 1。

复杂度 O(n^2)；矩形数量超过 `max_rects` 时按面积取最大的若干个并置
`truncated=True`，保证不会因单页上万个绘图对象导致处理时间失控（需求 13.2）。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..models.pdfstats import Rect

MAX_RECTS_DEFAULT = 1500


@dataclass(frozen=True, slots=True)
class UnionResult:
    area: float
    used: int
    truncated: bool


def union_area(rects: list[Rect], *, max_rects: int = MAX_RECTS_DEFAULT) -> UnionResult:
    """返回矩形并集面积。

    零面积矩形被忽略；输入为空返回 0。
    """
    usable = [r for r in rects if r.area > 0.0]
    truncated = False
    if len(usable) > max_rects:
        usable = sorted(usable, key=lambda r: r.area, reverse=True)[:max_rects]
        truncated = True
    if not usable:
        return UnionResult(0.0, 0, truncated)

    xs = sorted({r.x0 for r in usable} | {r.x1 for r in usable})
    total = 0.0
    for i in range(len(xs) - 1):
        x_left, x_right = xs[i], xs[i + 1]
        strip_width = x_right - x_left
        if strip_width <= 0:
            continue
        # 收集覆盖该竖条的矩形的 y 区间
        intervals = [
            (r.y0, r.y1) for r in usable if r.x0 <= x_left and r.x1 >= x_right and r.y1 > r.y0
        ]
        if not intervals:
            continue
        intervals.sort()
        covered = 0.0
        cur_start, cur_end = intervals[0]
        for y0, y1 in intervals[1:]:
            if y0 > cur_end:
                covered += cur_end - cur_start
                cur_start, cur_end = y0, y1
            elif y1 > cur_end:
                cur_end = y1
        covered += cur_end - cur_start
        total += covered * strip_width
    return UnionResult(total, len(usable), truncated)


def coverage_ratio(
    rects: list[Rect], page: Rect, *, max_rects: int = MAX_RECTS_DEFAULT
) -> float | None:
    """矩形并集相对页面的覆盖比，先裁剪到页面范围内，结果落在 [0,1]。

    页面面积为 0（异常页）时返回 None，而不是 0（G-03）。
    """
    if page.area <= 0:
        return None
    clipped = [r.clip_to(page) for r in rects]
    res = union_area(clipped, max_rects=max_rects)
    return min(1.0, res.area / page.area)
