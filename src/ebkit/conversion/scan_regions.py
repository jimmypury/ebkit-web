"""扫描页版面区域检测：找出插图、网格表和明显的独立算式。

输入是整页 RGB 渲染位图和 PDF 页空间中的文字行；输出区域坐标仍在 PDF
页空间，不裁图，由调用方按阅读顺序裁切。检测完全基于像素与文字行几何：

* 纸色用低阶曲面拟合估计，能跟随扫描阴影和带色纸面；与纸色的 Lab 距离
  构成内容掩码，扫描颗粒和纸纹被阈值、面积过滤压掉。
* 文字行（OCR 层及按字形行聚类得到的普通文本行）不参与插图判定；有色
  底纹里的整段文字也不会被当成插图。
* 网格表由横竖长直线求交、行与列聚类识别，整表作为一个 ``table``。
* 独立算式由带关系符/数学符号的短行及其上下分式行聚成块，标为
  ``formula``。
* 其余成片图形（照片、灰度图、带底色的插画、曲线图）合并为 ``figure``；
  页边框和线性分隔线会被剔除，几乎占满整页的候选不会作为插图返回。
"""

from __future__ import annotations

import re

import cv2
import fitz
import numpy as np

__all__ = ["detect_scan"]

_RELATION = set("=≠≈≤≥<>≡∝")
_ADVANCED = set("∑∏∫∮√∞∂∇∆±×÷⇒⇔←→↔∈∉⊂⊆∪∩∀∃^")
_SENTENCE = set("。，；！？、：")
_PROSE_WORDS = {"the", "and", "for", "with", "that", "this", "from", "where", "when",
                "which", "then", "than", "into", "over", "are", "was", "were", "has", "have"}


# ---------------------------------------------------------------------------
# 基础工具


def _channel_pixels(pix: fitz.Pixmap) -> np.ndarray:
    data = np.frombuffer(pix.samples, dtype=np.uint8)
    if data.size != pix.height * pix.width * pix.n:
        raise ValueError("像素缓冲区与页面尺寸不一致")
    data = data.reshape(pix.height, pix.width, pix.n)
    if pix.n == 1:
        return cv2.cvtColor(data, cv2.COLOR_GRAY2RGB)
    rgb = data[:, :, :3]
    if pix.n == 3:
        return np.ascontiguousarray(rgb)
    # 带 alpha 的图像按白底合成，避免透明区域被判成内容
    alpha = data[:, :, 3:4].astype(np.float32) / 255.0
    return np.ascontiguousarray((rgb * alpha + 255.0 * (1.0 - alpha)).astype(np.uint8))


def _fill(mask: np.ndarray, x0: float, y0: float, x1: float, y1: float) -> None:
    h, w = mask.shape[:2]
    x0, y0 = max(0, int(round(x0))), max(0, int(round(y0)))
    x1, y1 = min(w, int(round(x1))), min(h, int(round(y1)))
    if x1 > x0 and y1 > y0:
        mask[y0:y1, x0:x1] = 1


def _lines_px(lines, page_rect: fitz.Rect, w: int, h: int) -> list[tuple[str, float, float, float, float]]:
    """把 PDF 页空间文字行换算为像素坐标；无效行直接忽略。"""
    result: list[tuple[str, float, float, float, float]] = []
    if page_rect.width <= 0 or page_rect.height <= 0:
        return result
    sx, sy = w / page_rect.width, h / page_rect.height
    for row in lines or ():
        try:
            text, _size, raw = row
            rect = fitz.Rect(raw)
        except (TypeError, ValueError, AttributeError):
            continue
        text = str(text or "").strip()
        if not text:
            continue
        x0 = min(max((rect.x0 - page_rect.x0) * sx, 0.0), float(w))
        y0 = min(max((rect.y0 - page_rect.y0) * sy, 0.0), float(h))
        x1 = min(max((rect.x1 - page_rect.x0) * sx, 0.0), float(w))
        y1 = min(max((rect.y1 - page_rect.y0) * sy, 0.0), float(h))
        if x1 - x0 < 2 or y1 - y0 < 2:
            continue
        result.append((text, x0, y0, x1, y1))
    return result


def _to_page(box, page_rect: fitz.Rect, w: int, h: int) -> fitz.Rect:
    sx, sy = page_rect.width / w, page_rect.height / h
    x0, y0, x1, y1 = box
    return fitz.Rect(page_rect.x0 + x0 * sx, page_rect.y0 + y0 * sy,
                     page_rect.x0 + x1 * sx, page_rect.y0 + y1 * sy) & page_rect


# ---------------------------------------------------------------------------
# 纸色与内容掩码


def _paper_field(rgb: np.ndarray) -> np.ndarray:
    """用二次曲面拟合纸色（Lab），跟随扫描阴影；返回整页 float32 Lab 场。"""
    h, w = rgb.shape[:2]
    scale = min(1.0, 160.0 / max(1, min(h, w)))
    sw, sh = max(8, round(w * scale)), max(8, round(h * scale))
    small = cv2.resize(rgb, (sw, sh), interpolation=cv2.INTER_AREA)

    quant = (small // 16).astype(np.int32)
    keys = quant[..., 0] * 256 + quant[..., 1] * 16 + quant[..., 2]
    values, counts = np.unique(keys, return_counts=True)
    mode = np.median(small[keys == values[counts.argmax()]].reshape(-1, 3), axis=0)

    ring = max(2, round(0.02 * min(sh, sw)))
    border = np.concatenate([
        small[:ring].reshape(-1, 3), small[-ring:].reshape(-1, 3),
        small[:, :ring].reshape(-1, 3), small[:, -ring:].reshape(-1, 3),
    ])
    edge = np.median(border, axis=0)
    # 纸面通常比扫描黑边亮；两者取更亮者作为纸色起点。
    anchor = edge if float(edge.mean()) >= float(mode.mean()) else mode

    lab = cv2.cvtColor(small, cv2.COLOR_RGB2LAB).astype(np.float32)
    alab = cv2.cvtColor(anchor.astype(np.uint8).reshape(1, 1, 3), cv2.COLOR_RGB2LAB)
    flat = lab.reshape(-1, 3)
    dist = np.sqrt(((flat - alab.reshape(3).astype(np.float32)) ** 2).sum(axis=1))

    ys, xs = np.mgrid[0:sh, 0:sw].astype(np.float32)
    xn = xs / max(sw - 1, 1) * 2 - 1
    yn = ys / max(sh - 1, 1) * 2 - 1
    basis = np.stack([np.ones_like(xn), xn, yn, xn * xn, xn * yn, yn * yn], axis=-1).reshape(-1, 6)
    coeff = None
    for limit in (10.0, 6.0, 4.5):
        selected = dist <= limit
        if int(selected.sum()) < 32:
            break
        coeff, *_ = np.linalg.lstsq(basis[selected], flat[selected], rcond=None)
        dist = np.sqrt(((basis @ coeff - flat) ** 2).sum(axis=1))
    if coeff is None:
        return np.broadcast_to(alab.reshape(3).astype(np.float32), (h, w, 3)).copy()

    ysf, xsf = np.mgrid[0:h, 0:w].astype(np.float32)
    xf = xsf / max(w - 1, 1) * 2 - 1
    yf = ysf / max(h - 1, 1) * 2 - 1
    field = (coeff[0] + coeff[1] * xf[..., None] + coeff[2] * yf[..., None]
             + coeff[3] * (xf * xf)[..., None] + coeff[4] * (xf * yf)[..., None]
             + coeff[5] * (yf * yf)[..., None])
    return np.clip(field, 0, 255).astype(np.float32)


def _content_mask(rgb: np.ndarray, paper: np.ndarray) -> np.ndarray:
    smooth = cv2.medianBlur(rgb, 3)
    lab = cv2.cvtColor(smooth, cv2.COLOR_RGB2LAB).astype(np.float32)
    dist = np.sqrt(((lab - paper) ** 2).sum(axis=2))
    low = float(np.percentile(dist, 35))
    sample = dist[dist <= float(np.percentile(dist, 75))]
    spread = float(np.median(np.abs(sample - low))) if sample.size else 0.0
    threshold = float(np.clip(low + 5.0 * max(spread, 0.6) + 1.5, 5.0, 11.0))
    mask = dist > threshold
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    min_area = max(6, round(0.000004 * rgb.shape[0] * rgb.shape[1]))
    speck = stats[:, cv2.CC_STAT_AREA] < min_area
    speck[0] = False
    mask[speck[labels]] = False
    return mask


def _clean_border(mask: np.ndarray, rgb: np.ndarray) -> None:
    h, w = mask.shape
    band = max(2, round(0.005 * min(h, w)))
    mask[:band] = False
    mask[-band:] = False
    mask[:, :band] = False
    mask[:, -band:] = False
    # 扫描黑边/页框：靠外侧、整行整列几乎全是深色内容时清掉。
    luma = rgb.mean(axis=2)
    row_out = max(2, round(0.12 * h))
    col_out = max(2, round(0.12 * w))
    dark_rows = (luma.mean(axis=1) < 100.0) & (mask.mean(axis=1) > 0.55)
    dark_cols = (luma.mean(axis=0) < 100.0) & (mask.mean(axis=0) > 0.55)
    for r in list(np.nonzero(dark_rows[:row_out])[0]) + list(np.nonzero(dark_rows[h - row_out:])[0] + h - row_out):
        mask[int(r)] = False
    for c in list(np.nonzero(dark_cols[:col_out])[0]) + list(np.nonzero(dark_cols[w - col_out:])[0] + w - col_out):
        mask[:, int(c)] = False


# ---------------------------------------------------------------------------
# 文字行掩码


def _text_mask_from_lines(lines_px, w: int, h: int) -> np.ndarray:
    mask = np.zeros((h, w), np.uint8)
    for _text, x0, y0, x1, y1 in lines_px:
        pad = max(1.0, 0.10 * (y1 - y0))
        _fill(mask, x0 - pad, y0 - pad, x1 + pad, y1 + pad)
    return mask.astype(bool)


def _visual_text_lines(content: np.ndarray) -> list[tuple[int, int, int, int]]:
    """把形似字形的小连通域横向闭合成文字行，用于没有文本层的页面。

    汉字常由多个互不相连的笔画块组成，按字号聚类更容易漏行；这里只取
    小尺寸连通域做水平闭运算，文字行的范围即为字形实际范围。
    """
    h, w = content.shape
    long_edge = max(h, w)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(
        content.astype(np.uint8), connectivity=8)
    keep = np.zeros(count, dtype=bool)
    min_h = max(3, round(0.0018 * long_edge))
    max_h = round(0.095 * long_edge)
    max_w = 0.28 * long_edge
    min_area = max(4, round(0.000002 * w * h))
    for i in range(1, count):
        x, y, cw, ch, area = stats[i]
        if ch < min_h or ch > max_h or cw > max_w or cw < 2 or area < min_area:
            continue
        if max(cw, ch) / max(1, min(cw, ch)) > 20 or area / (cw * ch) < 0.05:
            continue
        keep[i] = True
    if int(keep.sum()) < 2:
        return []
    glyph_mask = keep[labels]
    lines: list[tuple[int, int, int, int]] = []
    for fraction in (0.018, 0.035):
        kernel = max(5, round(fraction * long_edge)) | 1
        closed = cv2.morphologyEx(
            glyph_mask.astype(np.uint8), cv2.MORPH_CLOSE,
            cv2.getStructuringElement(cv2.MORPH_RECT, (kernel, 1)))
        count, _, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=8)
        for i in range(1, count):
            x, y, cw, ch, _area = stats[i]
            if ch < min_h or ch > 1.2 * max_h or cw / max(1, ch) < 1.7:
                continue
            ink = float(glyph_mask[y:y + ch, x:x + cw].mean())
            if not 0.03 <= ink <= 0.80:
                continue
            lines.append((max(0, int(x) - 1), max(0, int(y) - 1),
                          min(w, int(x + cw) + 1), min(h, int(y + ch) + 1)))
    # 两个闭运算尺度会得到相同或嵌套的行框，去重后减少填罩开销。
    unique: dict[tuple[int, int, int, int], None] = {}
    for line in sorted(lines, key=lambda b: -((b[2] - b[0]) * (b[3] - b[1]))):
        if any(b[0] <= line[0] and line[2] <= b[2] and b[1] <= line[1] and line[3] <= b[3]
               for b in unique):
            continue
        unique[line] = None
    lines = list(unique)
    return lines


# ---------------------------------------------------------------------------
# 直线与表格


def _line_masks(gray: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    h, w = gray.shape
    ink = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 15)
    length = max(12, round(0.022 * max(w, h)))
    horiz = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (length, 1)))
    vert = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, length)))
    return horiz, vert


def _segments(mask: np.ndarray, horizontal: bool, min_len: int, max_thick: int) -> list[tuple[int, int, int, int]]:
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    result = []
    for i in range(1, count):
        x, y, cw, ch, _area = stats[i]
        if horizontal:
            if cw >= min_len and ch <= max_thick:
                result.append((x, y, x + cw, y + ch))
        elif ch >= min_len and cw <= max_thick:
            result.append((x, y, x + cw, y + ch))
    return result


def _clusters(values: list[tuple[float, float]], tolerance: float) -> list[tuple[float, float]]:
    """按位置聚类；value = (位置, 长度)，返回 (加权中心, 该簇总长度)。"""
    result: list[list[float]] = []
    for pos, length in sorted(values):
        weight = max(1.0, length)
        if result and abs(pos - result[-1][0] / result[-1][1]) <= tolerance:
            result[-1][0] += pos * weight
            result[-1][1] += weight
            result[-1][2] += length
        else:
            result.append([pos * weight, weight, length])
    return [(center / weight, total) for center, weight, total in result]


def _detect_tables(horiz: np.ndarray, vert: np.ndarray, hlines, vlines):
    h, w = horiz.shape
    long_edge = max(w, h)
    joined = cv2.bitwise_or(horiz, vert)
    size = max(3, round(0.006 * long_edge)) | 1
    grown = cv2.dilate(joined, cv2.getStructuringElement(cv2.MORPH_RECT, (size, size)))
    count, _, stats, _ = cv2.connectedComponentsWithStats(grown, connectivity=8)
    tables = []
    for i in range(1, count):
        gx, gy, gw, gh, _ = stats[i]
        x0, y0, x1, y1 = gx, gy, gx + gw, gy + gh
        if gw < 0.1 * w or gh < 0.03 * h:
            continue
        h_members = [s for s in hlines if x0 <= (s[0] + s[2]) / 2 <= x1 and y0 <= (s[1] + s[3]) / 2 <= y1]
        v_members = [s for s in vlines if x0 <= (s[0] + s[2]) / 2 <= x1 and y0 <= (s[1] + s[3]) / 2 <= y1]
        if len(h_members) < 2 or len(v_members) < 2:
            continue
        tight = (min(min(s[0] for s in h_members + v_members), x0),
                 min(min(s[1] for s in h_members + v_members), y0),
                 max(max(s[2] for s in h_members + v_members), x1),
                 max(max(s[3] for s in h_members + v_members), y1))
        tx0, ty0, tx1, ty1 = tight
        tw, th = tx1 - tx0, ty1 - ty0
        if tw < 0.1 * w or th < 0.03 * h or tw * th > 0.85 * w * h:
            continue
        if tw >= 0.92 * w and th >= 0.9 * h:
            continue
        row_tol = max(4.0, 0.012 * th)
        col_tol = max(4.0, 0.012 * tw)
        rows = _clusters([((s[1] + s[3]) / 2, s[2] - s[0]) for s in h_members], row_tol)
        cols = _clusters([((s[0] + s[2]) / 2, s[3] - s[1]) for s in v_members], col_tol)
        good_rows = [c for c in rows if c[1] >= 0.3 * tw]
        good_cols = [c for c in cols if c[1] >= 0.3 * th]
        if len(good_rows) < 2 or len(good_cols) < 2:
            continue
        if (len(good_rows) - 1) * (len(good_cols) - 1) < 4:
            continue
        pad = max(2, round(0.003 * long_edge))
        tables.append((max(0, tx0 - pad), max(0, ty0 - pad),
                       min(w, tx1 + pad), min(h, ty1 + pad)))
    return tables


# ---------------------------------------------------------------------------
# 独立算式


def _is_formula(text: str) -> bool:
    compact = "".join(text.split())
    if not compact or len(compact) > 120:
        return False
    if compact.endswith(".") or "://" in compact or "@" in compact:
        return False
    if any(ch in _SENTENCE for ch in compact):
        return False
    cjk = sum(1 for ch in compact if "\u3400" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff")
    if cjk > 1 or not any(ch.isalnum() for ch in compact):
        return False
    advanced = any(ch in _ADVANCED for ch in compact)
    # 带长英文单词或常见虚词的短行更像普通文字中的等号，不当作独立算式。
    words = re.findall(r"[A-Za-z]+", text)
    if not advanced and (any(len(word) >= 5 or word.lower() in _PROSE_WORDS for word in words)):
        return False
    letters = sum(1 for ch in compact if ch.isascii() and ch.isalpha())
    if letters > 24 and not advanced:
        return False
    if len(words) >= 5 and not advanced:
        return False
    has_relation = any(ch in _RELATION for ch in compact)
    if has_relation:
        return True
    if advanced and letters <= 12 and len(compact) <= 60:
        return True
    return False


def _overlap_area(a, b) -> float:
    ox = min(a[2], b[2]) - max(a[0], b[0])
    oy = min(a[3], b[3]) - max(a[1], b[1])
    return ox * oy if ox > 0 and oy > 0 else 0.0


def _detect_formulas(lines_px, content, table_boxes, w: int, h: int):
    if not lines_px:
        return []
    long_edge = max(w, h)

    def in_table(box) -> bool:
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        return any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for b in table_boxes)

    usable = [ln for ln in lines_px if not in_table(ln[1:])]
    blocks: list[list[float]] = []  # [x0, y0, x1, y1, 单位行高]
    for line in usable:
        if not _is_formula(line[0]):
            continue
        x0, y0, x1, y1 = line[1:]
        height = max(4.0, y1 - y0)
        target = None
        for block in blocks:
            vgap = max(block[1] - y1, y0 - block[3])
            if vgap > 0.45 * max(height, block[3] - block[1]):
                continue
            hgap = max(block[0] - x1, x0 - block[2])
            if hgap > max(3.0 * max(height, block[3] - block[1]), 0.10 * w):
                continue
            target = block
            break
        if target is None:
            blocks.append([x0, y0, x1, y1, height])
        else:
            target[0] = min(target[0], x0)
            target[1] = min(target[1], y0)
            target[2] = max(target[2], x1)
            target[3] = max(target[3], y1)
            target[4] = max(target[4], height)

    # 分式上下没有运算符的小行（分子、分母）并入算式。
    def absorb_lines() -> bool:
        changed = False
        for block in blocks:
            unit = block[4]
            for text, x0, y0, x1, y1 in usable:
                if block[0] <= x0 and x1 <= block[2] and block[1] <= y0 and y1 <= block[3]:
                    continue
                height = max(4.0, y1 - y0)
                if height > 1.8 * unit:
                    continue
                cx = (x0 + x1) / 2
                if not block[0] - 0.5 * unit <= cx <= block[2] + 0.5 * unit:
                    continue
                vgap = max(block[1] - y1, y0 - block[3])
                if vgap > 0.35 * unit:
                    continue
                if any(ch in _SENTENCE for ch in text) or len(text.strip()) > 60:
                    continue
                cjk = sum(1 for ch in text if "\u3400" <= ch <= "\u9fff")
                if cjk > 2 or not any(ch.isalnum() for ch in text):
                    continue
                block[0] = min(block[0], x0)
                block[1] = min(block[1], y0)
                block[2] = max(block[2], x1)
                block[3] = max(block[3], y1)
                changed = True
        return changed

    for _ in range(3):
        if not absorb_lines():
            break

    # 文本层可能漏掉斜体变量、被截断的行尾或分式横线；把算式块周围
    # 同行/上下相邻且字形大小相符的墨迹扩进外框（表格区域除外）。
    source = content.copy()
    for x0, y0, x1, y1 in table_boxes:
        source[max(0, int(y0)):max(0, int(y1)), max(0, int(x0)):max(0, int(x1))] = False
    count, _, stats, _ = cv2.connectedComponentsWithStats(source.astype(np.uint8), connectivity=8)
    comps = []
    for i in range(1, count):
        x, y, cw, ch, area = stats[i]
        if area >= 3:
            comps.append((float(x), float(y), float(x + cw), float(y + ch), float(cw), float(ch)))
    for block in blocks:
        unit = block[4]
        for _ in range(6):
            changed = False
            bx0, by0, bx1, by1 = block[:4]
            for cx0, cy0, cx1, cy1, cw, ch in comps:
                if cx0 >= bx0 and cx1 <= bx1 and cy0 >= by0 and cy1 <= by1:
                    continue
                if ch > 2.2 * unit or cw > 8.0 * unit:
                    continue
                overlap = min(by1, cy1) - max(by0, cy0)
                hgap = max(bx0 - cx1, cx0 - bx1)
                if overlap >= 0.5 * ch and hgap <= 2.5 * unit:
                    block[0] = min(block[0], cx0)
                    block[1] = min(block[1], cy0)
                    block[2] = max(block[2], cx1)
                    block[3] = max(block[3], cy1)
                    changed = True
                    continue
                vgap = max(by0 - cy1, cy0 - by1)
                if vgap <= 0.45 * unit and ch <= 1.8 * unit:
                    overlap_x = min(bx1, cx1) - max(bx0, cx0)
                    if overlap_x >= 0.5 * cw:
                        block[0] = min(block[0], cx0)
                        block[1] = min(block[1], cy0)
                        block[2] = max(block[2], cx1)
                        block[3] = max(block[3], cy1)
                        changed = True
            if not changed:
                break
        # 扩展后再并入与最终块重叠的文本行，取得含行距的完整外框。
        for _ in range(2):
            grown = False
            for _text, x0, y0, x1, y1 in usable:
                line_area = max(1.0, (x1 - x0) * (y1 - y0))
                if _overlap_area(block, (x0, y0, x1, y1)) < 0.5 * line_area:
                    continue
                if x0 < block[0] or y0 < block[1] or x1 > block[2] or y1 > block[3]:
                    block[0] = min(block[0], x0)
                    block[1] = min(block[1], y0)
                    block[2] = max(block[2], x1)
                    block[3] = max(block[3], y1)
                    grown = True
            if not grown:
                break

    pad = max(2.0, round(0.0035 * long_edge))
    return [(b[0] - pad, b[1] - pad, b[2] + pad, b[3] + pad) for b in blocks
            if (b[2] - b[0]) * (b[3] - b[1]) < 0.5 * w * h]


# ---------------------------------------------------------------------------
# 插图


def _merge_boxes(boxes: list[list[float]]) -> list[list[float]]:
    changed = True
    while changed:
        changed = False
        boxes.sort(key=lambda b: -(b[2] - b[0]) * (b[3] - b[1]))
        kept: list[list[float]] = []
        for box in boxes:
            area = (box[2] - box[0]) * (box[3] - box[1])
            for target in kept:
                target_area = (target[2] - target[0]) * (target[3] - target[1])
                inter = _overlap_area(box, target)
                if inter >= 0.5 * min(area, target_area):
                    target[0] = min(target[0], box[0])
                    target[1] = min(target[1], box[1])
                    target[2] = max(target[2], box[2])
                    target[3] = max(target[3], box[3])
                    changed = True
                    break
            else:
                kept.append(box)
        boxes = kept
    return boxes


def _detect_figures(content, text_mask, table_boxes, hlines, vlines, lines_px, w: int, h: int):
    long_edge = max(w, h)
    graphic = content & ~text_mask
    for x0, y0, x1, y1 in table_boxes:
        graphic[int(y0):int(y1), int(x0):int(x1)] = False
    gap = max(4, round(0.007 * long_edge))
    grown = cv2.dilate(graphic.astype(np.uint8), cv2.getStructuringElement(
        cv2.MORPH_ELLIPSE, (2 * gap + 1, 2 * gap + 1)))
    count, _, grown_stats, _ = cv2.connectedComponentsWithStats(grown, connectivity=8)
    boxes: list[list[float]] = []
    for i in range(1, count):
        x, y, cw, ch, _ = grown_stats[i]
        x0, y0, x1, y1 = x + gap, y + gap, x + cw - gap, y + ch - gap
        x0, y0, x1, y1 = max(0, x0), max(0, y0), min(w, x1), min(h, y1)
        if x1 > x0 and y1 > y0:
            boxes.append([float(x0), float(y0), float(x1), float(y1)])
    boxes = _merge_boxes(boxes)

    min_fig_area = 0.002 * w * h
    min_side = max(24, round(0.018 * long_edge))
    pad = max(2, round(0.0025 * long_edge))
    figures = []
    for bx0, by0, bx1, by1 in boxes:
        x0, y0, x1, y1 = int(bx0), int(by0), int(bx1), int(by1)
        bw, bh = x1 - x0, y1 - y0
        area = bw * bh
        if area < min_fig_area or min(bw, bh) < min_side or area > 0.80 * w * h:
            continue
        if bw >= 0.95 * w and bh >= 0.90 * h:
            continue
        sub = graphic[y0:y1, x0:x1]
        ink_ratio = float(sub.mean())
        text_ratio = float(text_mask[y0:y1, x0:x1].mean())
        n, _, _, _ = cv2.connectedComponentsWithStats(sub.astype(np.uint8), connectivity=8)
        parts = n - 1
        long_lines = 0
        for lx0, ly0, lx1, ly1 in hlines:
            if lx1 - lx0 >= 0.3 * bw and x0 <= (lx0 + lx1) / 2 <= x1 and y0 <= (ly0 + ly1) / 2 <= y1:
                long_lines += 1
        for lx0, ly0, lx1, ly1 in vlines:
            if ly1 - ly0 >= 0.3 * bh and x0 <= (lx0 + lx1) / 2 <= x1 and y0 <= (ly0 + ly1) / 2 <= y1:
                long_lines += 1
        solid = ink_ratio >= 0.28
        chart = long_lines >= 2 and ink_ratio >= 0.012
        drawn = ink_ratio >= 0.045 and parts >= 3 and min(bw, bh) >= 0.04 * long_edge and not solid
        if not (solid or chart or drawn):
            continue
        if text_ratio >= 0.18 and not chart:
            continue
        if bh <= 0.075 * h and bw >= 2.6 * bh and ink_ratio < 0.30 and long_lines < 2:
            continue
        # 把落在图形内部/紧贴的文字行吸收进外框，避免内部标签被裁掉。
        fx0, fy0, fx1, fy1 = float(x0), float(y0), float(x1), float(y1)
        for _text, tx0, ty0, tx1, ty1 in lines_px:
            inter = _overlap_area((tx0, ty0, tx1, ty1), (fx0, fy0, fx1, fy1))
            line_area = max(1.0, (tx1 - tx0) * (ty1 - ty0))
            if inter >= 0.5 * line_area:
                fx0, fy0 = min(fx0, tx0), min(fy0, ty0)
                fx1, fy1 = max(fx1, tx1), max(fy1, ty1)
        figures.append((max(0.0, fx0 - pad), max(0.0, fy0 - pad),
                        min(float(w), fx1 + pad), min(float(h), fy1 + pad)))
    return figures


# ---------------------------------------------------------------------------
# 入口


def detect_scan(
    pix: fitz.Pixmap,
    page_rect: fitz.Rect,
    lines: list[tuple[str, float, fitz.Rect]],
) -> list[tuple[str, fitz.Rect]]:
    """检测整页中的插图、网格表和独立算式，返回 PDF 页坐标中的区域框。"""
    if pix is None or pix.width < 8 or pix.height < 8:
        return []
    page_rect = fitz.Rect(page_rect)
    if page_rect.is_empty or page_rect.width <= 0 or page_rect.height <= 0:
        return []
    rgb = _channel_pixels(pix)
    h, w = rgb.shape[:2]
    lines_px = _lines_px(lines, page_rect, w, h)

    paper = _paper_field(rgb)
    content = _content_mask(rgb, paper)
    _clean_border(content, rgb)

    text_mask = _text_mask_from_lines(lines_px, w, h)
    for x0, y0, x1, y1 in _visual_text_lines(content):
        _fill(text_mask, x0 - 1, y0 - 1, x1 + 1, y1 + 1)

    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    horiz, vert = _line_masks(gray)
    long_edge = max(w, h)
    min_len = max(16, round(0.025 * long_edge))
    max_thick = max(5, round(0.012 * long_edge))
    line_h = _segments(horiz, True, min_len, max_thick)
    line_v = _segments(vert, False, min_len, max_thick)
    tables = _detect_tables(horiz, vert, line_h, line_v)
    formulas = _detect_formulas(lines_px, content, tables, w, h)
    figures = _detect_figures(content, text_mask, tables, line_h, line_v, lines_px, w, h)

    candidates: list[tuple[str, tuple[float, float, float, float]]] = []
    candidates += [("table", box) for box in tables]
    candidates += [("figure", box) for box in figures]
    candidates += [("formula", box) for box in formulas]
    candidates.sort(key=lambda item: (-((item[1][2] - item[1][0]) * (item[1][3] - item[1][1])), item[0]))
    kept: list[tuple[str, tuple[float, float, float, float]]] = []
    for kind, box in candidates:
        area = max(1.0, (box[2] - box[0]) * (box[3] - box[1]))
        covered = 0.0
        for _k, other in kept:
            covered += _overlap_area(box, other)
        if covered >= 0.55 * area:
            continue
        kept.append((kind, box))

    result = [(kind, _to_page(box, page_rect, w, h)) for kind, box in kept]
    result = [(kind, rect) for kind, rect in result if not rect.is_empty]
    result.sort(key=lambda item: (round(item[1].y0, 1), round(item[1].x0, 1)))
    return result
