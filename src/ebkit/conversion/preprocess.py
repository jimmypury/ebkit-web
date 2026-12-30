"""专业图像预处理：透视/裁边、纠偏、弯曲拉直、影调处理与拆页。

- ``validate_options`` 把客户端选项补齐默认值并严格校验，错误统一抛中文 ``ValueError``。
- ``preview`` 与 ``prepare_pdf`` 共用同一套处理流程：先在原图上做透视或裁边，再旋转、
  去斜、弯曲拉直、自动裁边和影调处理，最后按结果宽度拆页，并把每张输出缩放到长边 ``edge``。
- PDF 始终按显示方向渲染；替换页是无文字栅格页，页面物理尺寸按像素密度换算，因此没有
  几何变换时保持原来的页面尺寸（DPI 不变）。原件只读，写入时先落临时文件再整体替换。
"""
from __future__ import annotations

import base64
import math
import os
import tempfile
from pathlib import Path

import fitz

MAX_PAGES = 3000
MAX_RENDER_PIXELS = 24_000_000
MAX_RENDER_LONG_EDGE = 8000
MAX_WORK_PIXELS = 40_000_000
MAX_PAGE_POINTS = 14400.0
MIN_OUTPUT_EDGE = 32
MIN_PERSPECTIVE_EDGE = 64
RENDER_BUFFER = 1.25

BOOL_OPTIONS = ('deskew', 'auto_crop', 'denoise', 'background', 'sharpen',
                'grayscale', 'binarize', 'invert')
SPLIT_MODES = ('none', 'ltr', 'rtl')
DEFAULTS = {
    'deskew': False, 'auto_crop': False, 'denoise': False, 'background': False,
    'sharpen': False, 'grayscale': False, 'binarize': False, 'invert': False,
    'rotate': 0, 'angle': 0, 'brightness': 0, 'contrast': 100, 'edge': 2400,
    'split': 'none', 'split_at': 500, 'crop': [0, 0, 1000, 1000],
    'perspective': None, 'dewarp': 0,
}


# ------------------------------------------------------------------ options


def _number(name, value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'选项 {name} 必须为数字')
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f'选项 {name} 必须为有限数字')
    if not low <= value <= high:
        raise ValueError(f'选项 {name} 必须在 {low} 到 {high} 之间')
    return int(value) if isinstance(value, int) else float(value)


def _integer(name, value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'选项 {name} 必须为整数')
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f'选项 {name} 必须为整数')
        value = int(value)
    if not low <= value <= high:
        raise ValueError(f'选项 {name} 必须在 {low} 到 {high} 之间')
    return int(value)


def _crop(value):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError('选项 crop 必须为 [左, 上, 右, 下] 四个数字')
    parts = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError('选项 crop 的四个值必须为数字')
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError('选项 crop 的取值必须为有限数字')
        if not 0 <= item <= 1000:
            raise ValueError('选项 crop 的取值必须在 0 到 1000 之间')
        parts.append(item if isinstance(item, int) else float(item))
    left, top, right, bottom = parts
    if right - left < 10 or bottom - top < 10:
        raise ValueError('选项 crop 的裁边跨度至少为原图的 1%（归一化 10）')
    return parts


def _perspective(value):
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError('选项 perspective 必须为 4 个 [x, y] 点（左上、右上、右下、左下）')
    points = []
    for point in value:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError('选项 perspective 的每个点必须为 [x, y]')
        pair = []
        for item in point:
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                raise ValueError('选项 perspective 的坐标必须为数字')
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError('选项 perspective 的坐标必须为有限数字')
            if not 0 <= item <= 1000:
                raise ValueError('选项 perspective 的坐标必须在 0 到 1000 之间')
            pair.append(item if isinstance(item, int) else float(item))
        points.append(pair)
    for index in range(4):
        x1, y1 = points[index]
        x2, y2 = points[(index + 1) % 4]
        if math.hypot(x2 - x1, y2 - y1) < 20:
            raise ValueError('选项 perspective 的每条边至少为原图的 2%（归一化 20）')
    for index in range(4):
        ax, ay = points[index]
        bx, by = points[(index + 1) % 4]
        cx, cy = points[(index + 2) % 4]
        if (bx - ax) * (cy - by) - (by - ay) * (cx - bx) <= 0:
            raise ValueError('选项 perspective 的四点必须按左上、右上、右下、左下顺序构成凸四边形')
    return points


def validate_options(options: dict) -> dict:
    """校验并补齐图像处理选项；未知键、错误类型、非有限数或越界均抛 ValueError。"""
    if not isinstance(options, dict):
        raise ValueError('选项必须为对象')
    unknown = [key for key in options if key not in DEFAULTS]
    if unknown:
        raise ValueError('未知选项：' + '、'.join(str(key) for key in unknown))
    result = {}
    for name in BOOL_OPTIONS:
        value = options.get(name, False)
        if type(value) is not bool:
            raise ValueError(f'选项 {name} 必须为布尔值')
        result[name] = value
    result['rotate'] = _integer('rotate', options.get('rotate', 0), 0, 360)
    if result['rotate'] not in (0, 90, 180, 270):
        raise ValueError('选项 rotate 只能为 0、90、180 或 270')
    result['angle'] = _number('angle', options.get('angle', 0), -15, 15)
    result['brightness'] = _number('brightness', options.get('brightness', 0), -100, 100)
    result['contrast'] = _number('contrast', options.get('contrast', 100), 50, 200)
    result['edge'] = _integer('edge', options.get('edge', 2400), 1200, 4000)
    mode = options.get('split', 'none')
    if not isinstance(mode, str) or mode not in SPLIT_MODES:
        raise ValueError("选项 split 只能为 'none'、'ltr' 或 'rtl'")
    result['split'] = mode
    result['split_at'] = _integer('split_at', options.get('split_at', 500), 100, 900)
    result['crop'] = _crop(options.get('crop', [0, 0, 1000, 1000]))
    result['perspective'] = _perspective(options.get('perspective'))
    result['dewarp'] = _number('dewarp', options.get('dewarp', 0), -100, 100)
    return result


# ------------------------------------------------------------------ pixels


def _border_color(img):
    import numpy as np

    if img.ndim == 2:
        pixels = np.concatenate([img[0], img[-1], img[:, 0], img[:, -1]])
        return int(np.median(pixels))
    pixels = np.concatenate([img[0], img[-1], img[:, 0], img[:, -1]], axis=0)
    return tuple(int(value) for value in np.median(pixels, axis=0))


def _crop_image(img, crop):
    import numpy as np

    height, width = img.shape[:2]
    left, top, right, bottom = crop
    x0 = max(0, min(width - 1, int(round(left * width / 1000.0))))
    x1 = max(x0 + 1, min(width, int(round(right * width / 1000.0))))
    y0 = max(0, min(height - 1, int(round(top * height / 1000.0))))
    y1 = max(y0 + 1, min(height, int(round(bottom * height / 1000.0))))
    return np.ascontiguousarray(img[y0:y1, x0:x1])


def _warp_perspective(img, points):
    import cv2
    import numpy as np

    height, width = img.shape[:2]
    source = np.array([[x * width / 1000.0, y * height / 1000.0] for x, y in points],
                      dtype=np.float32)
    tl, tr, br, bl = source
    out_w = int(round(max(float(np.linalg.norm(tr - tl)), float(np.linalg.norm(br - bl)))))
    out_h = int(round(max(float(np.linalg.norm(bl - tl)), float(np.linalg.norm(br - tr)))))
    if out_w < MIN_PERSPECTIVE_EDGE or out_h < MIN_PERSPECTIVE_EDGE:
        raise ValueError('透视校正后的图像过小（宽高至少 64 像素），请调整四角或提高输出长边')
    target = np.array([[0, 0], [out_w, 0], [out_w, out_h], [0, out_h]], dtype=np.float32)
    matrix = cv2.getPerspectiveTransform(source, target)
    return cv2.warpPerspective(img, matrix, (out_w, out_h), flags=cv2.INTER_CUBIC,
                               borderMode=cv2.BORDER_REPLICATE)


def _skew_clockwise(img):
    """估计内容整体的顺时针倾斜角（度）；置信不足或页面空白时返回 0。"""
    import cv2
    import numpy as np

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    height, width = gray.shape
    factor = min(1.0, 800.0 / max(height, width))
    if factor < 1.0:
        gray = cv2.resize(gray, (max(1, int(round(width * factor))),
                                 max(1, int(round(height * factor)))),
                          interpolation=cv2.INTER_AREA)
    gray = cv2.GaussianBlur(gray, (3, 3), 0)
    _, ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    if ink.mean() > 127:
        ink = 255 - ink
    if ink.mean() < 0.1:
        return 0.0
    height, width = ink.shape
    center = (width / 2.0, height / 2.0)

    def score(angle_ccw):
        matrix = cv2.getRotationMatrix2D(center, angle_ccw, 1.0)
        rotated = cv2.warpAffine(ink, matrix, (width, height),
                                 flags=cv2.INTER_NEAREST, borderValue=0)
        profile = rotated.sum(axis=1, dtype=np.float64)
        return float(np.square(np.diff(profile)).sum())

    coarse = np.arange(-15.0, 15.0001, 1.0)
    values = [score(float(angle)) for angle in coarse]
    best_index = int(np.argmax(values))
    best_angle = float(coarse[best_index])
    best_score = values[best_index]
    for angle in np.arange(best_angle - 1.0, best_angle + 1.0001, 0.1):
        value = score(float(angle))
        if value > best_score:
            best_score = value
            best_angle = float(angle)
    zero_score = score(0.0)
    if abs(best_angle) < 0.3 or best_score <= zero_score * 1.02:
        return 0.0
    return round(best_angle, 2)


def _rotate_quarter(img, degrees):
    import cv2

    code = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180,
            270: cv2.ROTATE_90_COUNTERCLOCKWISE}[degrees]
    return cv2.rotate(img, code)


def _rotate_expand(img, clockwise):
    import cv2

    height, width = img.shape[:2]
    matrix = cv2.getRotationMatrix2D((width / 2.0, height / 2.0), -clockwise, 1.0)
    cos, sin = abs(matrix[0, 0]), abs(matrix[0, 1])
    new_w = int(math.ceil(width * cos + height * sin - 1e-6))
    new_h = int(math.ceil(height * cos + width * sin - 1e-6))
    matrix[0, 2] += new_w / 2.0 - width / 2.0
    matrix[1, 2] += new_h / 2.0 - height / 2.0
    return cv2.warpAffine(img, matrix, (new_w, new_h), flags=cv2.INTER_CUBIC,
                          borderMode=cv2.BORDER_CONSTANT, borderValue=_border_color(img))


def _dewarp(img, value):
    """竖向参数化曲面校正：正值把中部下垂（∪）的文字向上拉直，负值反之。"""
    import cv2
    import numpy as np

    height, width = img.shape[:2]
    amount = (value / 100.0) * 0.06 * height
    xs = np.arange(width, dtype=np.float32)
    u = (xs - (width - 1) / 2.0) / (width / 2.0)
    shift = (amount * (1.0 - u * u)).astype(np.float32)
    result = np.empty_like(img)
    band = max(1, 4_000_000 // max(1, width))
    for top in range(0, height, band):
        bottom = min(height, top + band)
        rows = bottom - top
        map_x = np.empty((rows, width), dtype=np.float32)
        map_x[:] = xs[None, :]
        map_y = np.empty((rows, width), dtype=np.float32)
        map_y[:] = np.arange(top, bottom, dtype=np.float32)[:, None] + shift[None, :]
        result[top:bottom] = cv2.remap(img, map_x, map_y, cv2.INTER_LINEAR,
                                       borderMode=cv2.BORDER_REPLICATE)
    return result


def _auto_crop(img):
    import cv2
    import numpy as np

    height, width = img.shape[:2]
    background = _border_color(img)
    if img.ndim == 2:
        difference = np.abs(img.astype(np.int16) - background).astype(np.uint8)
    else:
        difference = np.max(
            np.abs(img.astype(np.int16) - np.array(background, dtype=np.int16)), axis=2
        ).astype(np.uint8)
    difference = cv2.GaussianBlur(difference, (3, 3), 0)
    mask = (difference > 22).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), dtype=np.uint8))
    rows = np.flatnonzero(mask.any(axis=1))
    columns = np.flatnonzero(mask.any(axis=0))
    if rows.size == 0 or columns.size == 0:
        return img, {'applied': False, 'reason': '无内容'}
    x0, x1 = int(columns[0]), int(columns[-1]) + 1
    y0, y1 = int(rows[0]), int(rows[-1]) + 1
    if (x1 - x0) < 0.05 * width or (y1 - y0) < 0.05 * height:
        return img, {'applied': False, 'reason': '内容范围过小'}
    pad = max(2, int(round(max(height, width) * 0.006)))
    nx0, ny0 = max(0, x0 - pad), max(0, y0 - pad)
    nx1, ny1 = min(width, x1 + pad), min(height, y1 + pad)
    if nx0 == 0 and ny0 == 0 and nx1 == width and ny1 == height:
        return img, {'applied': False, 'reason': '内容已铺满页边'}
    cropped = np.ascontiguousarray(img[ny0:ny1, nx0:nx1])
    return cropped, {'applied': True, 'box': [nx0, ny0, nx1, ny1],
                     'width': nx1 - nx0, 'height': ny1 - ny0}


def _fix_background(img):
    """用低分辨率闭运算估计纸面光照，再按纸面归一化并压掉浅灰透印。"""
    import cv2
    import numpy as np

    height, width = img.shape[:2]
    factor = min(1.0, 320.0 / max(height, width))
    small_w = max(8, int(round(width * factor)))
    small_h = max(8, int(round(height * factor)))
    small = cv2.resize(img, (small_w, small_h), interpolation=cv2.INTER_AREA)
    size = max(3, int(round(min(small_w, small_h) * 0.05)) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))
    closed = cv2.morphologyEx(small, cv2.MORPH_CLOSE, kernel)
    closed = cv2.GaussianBlur(closed, (0, 0), max(1.0, min(small_w, small_h) / 32.0))
    background = cv2.resize(closed, (width, height), interpolation=cv2.INTER_LINEAR)
    background = np.maximum(background.astype(np.float32), 32.0)
    corrected = img.astype(np.float32) * (255.0 / background)
    corrected = (corrected - 8.0) * (255.0 / 216.0)
    return np.clip(corrected, 0, 255).astype(np.uint8)


def _denoise(img):
    import cv2

    # 先中值去孤立噪点/扫描尘点，再用保边双边滤波压平底噪。
    cleaned = cv2.medianBlur(img, 3)
    return cv2.bilateralFilter(cleaned, 7, 40, 7)


def _sharpen(img):
    import cv2

    blurred = cv2.GaussianBlur(img, (0, 0), 1.0)
    return cv2.addWeighted(img, 1.7, blurred, -0.7, 0)


def _tone(img, brightness, contrast):
    import numpy as np

    alpha = float(contrast) / 100.0
    beta = float(brightness) * 2.55
    adjusted = (img.astype(np.float32) - 127.5) * alpha + 127.5 + beta
    return np.clip(adjusted, 0, 255).astype(np.uint8)


def _binarize(img):
    import cv2

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    height, width = gray.shape
    block = int(round(max(height, width) / 50.0)) | 1
    block = max(15, min(151, block))
    limit = min(height, width)
    if limit % 2 == 0:
        limit -= 1
    limit = max(3, limit)
    block = max(3, min(block, limit))
    if block % 2 == 0:
        block -= 1
    return cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                 cv2.THRESH_BINARY, block, 10)


def _split(img, mode, at):
    import numpy as np

    width = img.shape[1]
    if width < 2:
        raise ValueError('图像宽度不足，无法拆页')
    cut = int(round(width * at / 1000.0))
    cut = max(1, min(width - 1, cut))
    left = np.ascontiguousarray(img[:, :cut])
    right = np.ascontiguousarray(img[:, cut:])
    if mode == 'ltr':
        return [left, right], ['left', 'right'], cut
    return [right, left], ['right', 'left'], cut


def _resize_long_edge(img, edge):
    import cv2

    height, width = img.shape[:2]
    long_edge = max(height, width)
    if long_edge == edge:
        return img
    interpolation = cv2.INTER_AREA if long_edge > edge else cv2.INTER_CUBIC
    if width >= height:
        new_w = edge
        new_h = max(1, int(round(height * edge / float(width))))
    else:
        new_h = edge
        new_w = max(1, int(round(width * edge / float(height))))
    return cv2.resize(img, (new_w, new_h), interpolation=interpolation)


def _limit_work(img, pt_per_px, notes):
    import cv2

    pixels = img.shape[0] * img.shape[1]
    if pixels <= MAX_WORK_PIXELS:
        return img, pt_per_px
    factor = math.sqrt(MAX_WORK_PIXELS / float(pixels))
    width = max(1, int(round(img.shape[1] * factor)))
    height = max(1, int(round(img.shape[0] * factor)))
    resized = cv2.resize(img, (width, height), interpolation=cv2.INTER_AREA)
    actual = width / float(img.shape[1])
    notes.append('几何校正后图像过大，已限制工作分辨率')
    return resized, pt_per_px / actual


# ------------------------------------------------------------------ pipeline


def _process_page(image, options, pt_per_px):
    """对一页显示方向图像完成全部处理，返回输出图像（未编码）、变换信息和提示。"""
    import cv2

    notes = []
    height, width = image.shape[:2]
    img = image
    points = float(pt_per_px)
    meta = {
        'rendered': {
            'width': int(width), 'height': int(height),
            'dpi': round(72.0 / points, 2),
            'page_width_pt': round(width * points, 3),
            'page_height_pt': round(height * points, 3),
        },
        'perspective': False,
        'crop': None,
        'rotate': options['rotate'],
        'angle': options['angle'],
        'deskew': 0.0,
        'rotation': 0.0,
        'dewarp': options['dewarp'],
        'auto_crop': None,
        'split': None,
        'crop_ignored': False,
    }
    crop = options['crop']
    default_crop = crop == [0, 0, 1000, 1000]
    if options['perspective'] is not None:
        if not default_crop:
            meta['crop_ignored'] = True
            notes.append('已提供透视四点，手动裁边不生效')
        img = _warp_perspective(img, options['perspective'])
        meta['perspective'] = True
        img, points = _limit_work(img, points, notes)
    elif not default_crop:
        img = _crop_image(img, crop)
        meta['crop'] = list(crop)
    if options['rotate']:
        img = _rotate_quarter(img, options['rotate'])
    deskew_clockwise = 0.0
    if options['deskew']:
        tilt = _skew_clockwise(img)
        if abs(tilt) < 0.25:
            notes.append('自动去斜：未检测到明显倾斜')
        else:
            deskew_clockwise = -tilt
            direction = '逆时针' if tilt > 0 else '顺时针'
            notes.append(f'自动去斜：检测到页面倾斜约 {abs(tilt):.1f}°，已{direction}校正')
    total_rotation = deskew_clockwise + float(options['angle'])
    if abs(total_rotation) > 1e-6:
        img = _rotate_expand(img, total_rotation)
        img, points = _limit_work(img, points, notes)
    meta['deskew'] = round(deskew_clockwise, 2)
    meta['rotation'] = round(total_rotation, 2)
    if options['dewarp']:
        img = _dewarp(img, options['dewarp'])
    if options['auto_crop']:
        img, auto = _auto_crop(img)
        meta['auto_crop'] = auto
        if auto['applied']:
            notes.append(f'自动裁边：已裁去空白页边（保留 {auto["width"]}×{auto["height"]} 像素内容区）')
        else:
            notes.append('自动裁边：未找到可安全裁去的空白页边，保持原样')
    if min(img.shape[:2]) < 8:
        raise ValueError('处理后图像过小，请调整裁边、透视或输出长边')
    if options['denoise']:
        img = _denoise(img)
    if options['background']:
        img = _fix_background(img)
        notes.append('背景校正：已压平阴影与透印，浅色文字和图像可能变淡')
    if options['sharpen']:
        img = _sharpen(img)
    if options['grayscale']:
        img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    if options['brightness'] != 0 or options['contrast'] != 100:
        img = _tone(img, options['brightness'], options['contrast'])
    if options['binarize']:
        img = _binarize(img)
    if options['invert']:
        img = cv2.bitwise_not(img)

    chunks = [(img, None)]
    if options['split'] != 'none':
        pieces, segments, cut = _split(img, options['split'], options['split_at'])
        chunks = list(zip(pieces, segments))
        order = '先左后右' if options['split'] == 'ltr' else '先右后左'
        meta['split'] = {
            'mode': options['split'], 'at': options['split_at'],
            'width': int(img.shape[1]), 'cut_px': int(cut), 'segments': list(segments),
        }
        notes.append(f'拆页：在宽度 {options["split_at"]}‰ 处拆为 2 页（{order}）')

    edge = int(options['edge'])
    outputs = []
    output_meta = []
    for piece, segment in chunks:
        piece_h, piece_w = piece.shape[:2]
        long_edge = max(piece_h, piece_w)
        resized = _resize_long_edge(piece, edge)
        final_h, final_w = resized.shape[:2]
        if min(final_h, final_w) < MIN_OUTPUT_EDGE:
            raise ValueError('处理后图像过小或过于狭长（最短边不足 32 像素），请调整裁边、透视或输出长边')
        upscaled = long_edge < edge
        new_points = points * long_edge / float(edge)
        dpi = 72.0 / new_points
        page_w = final_w * new_points
        page_h = final_h * new_points
        if not (0 < page_w <= MAX_PAGE_POINTS and 0 < page_h <= MAX_PAGE_POINTS):
            raise ValueError('输出页面尺寸超出 PDF 支持范围，请检查源页尺寸')
        if upscaled:
            notes.append(f'源分辨率不足：由长边 {long_edge} 像素放大到 {edge} 像素，细节可能不足')
        outputs.append(resized)
        output_meta.append({
            'width': int(final_w), 'height': int(final_h), 'dpi': round(dpi, 2),
            'page_width_pt': round(page_w, 3), 'page_height_pt': round(page_h, 3),
            'segment': segment, 'upscaled': bool(upscaled),
            'pre_width': int(piece_w), 'pre_height': int(piece_h),
        })
    meta['outputs'] = output_meta
    return {'images': outputs, 'meta': meta, 'notes': list(dict.fromkeys(notes))}


def _render_scale(width_pt, height_pt, options):
    edge = int(options['edge'])
    width, height = ((height_pt, width_pt) if options['rotate'] in (90, 270)
                     else (width_pt, height_pt))
    if options['split'] != 'none':
        fraction = options['split_at'] / 1000.0
        need = max(min(fraction, 1.0 - fraction) * width, height)
        scale = edge / max(need, 1e-6)
    else:
        scale = edge * RENDER_BUFFER / max(width, height, 1e-6)
    scale = min(scale, math.sqrt(MAX_RENDER_PIXELS / max(width_pt * height_pt, 1e-9)))
    scale = min(scale, MAX_RENDER_LONG_EDGE / max(width_pt, height_pt, 1e-9))
    return scale


def _render(page, scale):
    import cv2
    import numpy as np

    pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    try:
        if pixmap.width < 1 or pixmap.height < 1:
            raise ValueError('源页无法渲染')
        samples = np.frombuffer(pixmap.samples, dtype=np.uint8)
        array = samples.reshape(pixmap.height, pixmap.width, pixmap.n)
        if pixmap.n == 1:
            image = cv2.cvtColor(np.ascontiguousarray(array[:, :, 0]), cv2.COLOR_GRAY2BGR)
        else:
            image = cv2.cvtColor(np.ascontiguousarray(array[:, :, :3]), cv2.COLOR_RGB2BGR)
    finally:
        del pixmap
    return image, float(page.rect.width) / image.shape[1]


def _page_result(page, options):
    width_pt, height_pt = float(page.rect.width), float(page.rect.height)
    if not (0 < width_pt <= MAX_PAGE_POINTS and 0 < height_pt <= MAX_PAGE_POINTS):
        raise ValueError('源页尺寸异常，无法处理')
    scale = _render_scale(width_pt, height_pt, options)
    image, pt_per_px = _render(page, scale)
    return _process_page(image, options, pt_per_px)


def _ensure_unlocked(document, message):
    if document.needs_pass and not document.authenticate(''):
        raise ValueError(message)


def _encode(image, extension, quality=92):
    import cv2

    params = []
    if extension == '.jpg':
        params = [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]
    ok, buffer = cv2.imencode(extension, image, params)
    if not ok:
        raise ValueError('图像编码失败')
    return buffer.tobytes()


def _clean_pages(pages):
    if not isinstance(pages, (list, tuple)):
        raise ValueError('pages 必须为页码列表')
    unique = set()
    for value in pages:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError('pages 中的页码必须为整数')
        if value < 1:
            raise ValueError('页码必须从 1 开始')
        unique.add(value)
    if not unique:
        raise ValueError('请至少选择一页进行处理')
    if len(unique) > MAX_PAGES:
        raise ValueError(f'单次处理的页数不能超过 {MAX_PAGES} 页')
    return sorted(unique)


def _page_numbers_text(numbers, limit=20):
    shown = '、'.join(str(number) for number in numbers[:limit])
    if len(numbers) > limit:
        return f'第 {shown} 页等共 {len(numbers)} 页'
    return f'第 {shown} 页'


def _report_notes(options, transforms, selected, generated, total, page_labels,
                  labels_kept, xmp, xmp_kept, dropped_links):
    notes = []
    if options['background']:
        notes.append('已启用背景校正：阴影与透印被压淡，浅色文字和图像可能变淡，请核对。')
    ignored = [item['page'] for item in transforms if item.get('crop_ignored')]
    if ignored:
        notes.append(f'已提供透视四点、手动裁边未生效的页：{_page_numbers_text(ignored)}。')
    split_pages = [item['page'] for item in transforms if item.get('split')]
    if split_pages:
        notes.append(f'已拆分的页：{_page_numbers_text(split_pages)}；新页号见 page_map，其后页号顺延。')
    upscaled = [item['page'] for item in transforms
                if any(output.get('upscaled') for output in item['outputs'])]
    if upscaled:
        notes.append(f'源分辨率不足、输出经过放大的页：{_page_numbers_text(upscaled)}。')
    clipped = [item['page'] for item in transforms
               if item.get('auto_crop') and not item['auto_crop']['applied']]
    if clipped:
        notes.append(f'自动裁边未找到可安全裁去的页边：{_page_numbers_text(clipped)}。')
    if options['deskew']:
        flat = [item['page'] for item in transforms if abs(item.get('deskew', 0)) < 0.01]
        if flat:
            notes.append(f'自动去斜未检测到明显倾斜：{_page_numbers_text(flat)}。')
    if page_labels:
        notes.append('页面标签已按新页号映射。' if labels_kept else '页面标签无法迁移，已跳过。')
    if xmp and not xmp_kept:
        notes.append('XMP 元数据无法迁移，已跳过。')
    if dropped_links:
        notes.append(f'{dropped_links} 个原有链接无法映射，已跳过。')
    notes.append(f'共处理 {len(selected)} 页，生成 {generated} 页；新 PDF 共 {total} 页。'
                 '所选页已替换为无文字栅格页，原文字层、批注与链接已移除；未选页内容保持原样。')
    notes.append('书签与文档元数据已保留并按新页号映射；原 PDF 文件未被修改。')
    return notes


# ------------------------------------------------------------------ public API


def preview(output: Path, n: int, options: dict) -> dict:
    """读取 output/book.pdf 第 n 页（显示方向），返回处理后的 JPEG 样张与说明。"""
    opts = validate_options(options)
    if isinstance(n, bool) or not isinstance(n, int):
        raise ValueError('页码必须为整数')
    path = Path(output) / 'book.pdf'
    if not path.is_file():
        raise ValueError('找不到转换成品 book.pdf')
    try:
        book = fitz.open(path)
    except Exception:
        raise ValueError('无法打开转换成品 PDF') from None
    try:
        _ensure_unlocked(book, '转换成品 PDF 已加密，无法预览')
        if n < 1 or n > book.page_count:
            raise ValueError(f'页码必须在 1 到 {book.page_count} 之间')
        result = _page_result(book[n - 1], opts)
    finally:
        book.close()
    images = []
    for image in result['images']:
        encoded = base64.b64encode(_encode(image, '.jpg', 85)).decode('ascii')
        images.append('data:image/jpeg;base64,' + encoded)
    first = result['images'][0]
    return {'images': images, 'notes': result['notes'],
            'width': int(first.shape[1]), 'height': int(first.shape[0])}


def prepare_pdf(source: Path, destination: Path, pages: list[int], options: dict,
                progress=None) -> dict:
    """只把所选页替换为处理后的无文字栅格页，保留其余页、书签、链接和元数据。"""
    opts = validate_options(options)
    selected = _clean_pages(pages)
    if progress is not None and not callable(progress):
        raise ValueError('progress 必须为可调用对象')
    source = Path(source)
    destination = Path(destination)
    if not source.is_file():
        raise ValueError('找不到源 PDF 文件')
    if destination.exists() and destination.is_dir():
        raise ValueError('目标路径是目录，无法写入 PDF')
    if source.resolve() == destination.resolve():
        raise ValueError('目标文件不能与源 PDF 文件相同')
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise ValueError('无法创建目标目录') from None

    def tell(percent, label):
        if progress is not None:
            progress(int(percent), label)

    tell(0, '检查源 PDF')
    try:
        book = fitz.open(source)
    except Exception:
        raise ValueError('无法打开源 PDF 文件') from None
    output = None
    try:
        _ensure_unlocked(book, '源 PDF 已加密，无法处理')
        total = book.page_count
        if total < 1:
            raise ValueError('源 PDF 没有页面')
        if total > MAX_PAGES:
            raise ValueError(f'源 PDF 页数超过 {MAX_PAGES} 页上限')
        for page_number in selected:
            if page_number > total:
                raise ValueError(f'页码超出范围：第 {page_number} 页（共 {total} 页）')
        added = len(selected) if opts['split'] != 'none' else 0
        if total + added > MAX_PAGES:
            raise ValueError(f'拆分后页数将达到 {total + added} 页，超过 {MAX_PAGES} 页上限')
        toc = book.get_toc(simple=True)
        metadata = book.metadata or {}
        xmp = book.get_xml_metadata()
        page_labels = book.get_page_labels()
        output = fitz.open()
        selected_set = set(selected)
        page_map = {}
        transforms = []
        outputs = []
        next_new = 1
        tell(2, f'准备处理 {len(selected)} 页')
        index = 0
        current = 1
        while current <= total:
            if current in selected_set:
                tell(2 + int(90 * index / len(selected)),
                     f'处理第 {current} 页（{index + 1} / {len(selected)}）')
                result = _page_result(book[current - 1], opts)
                new_pages = []
                extension = '.png' if opts['binarize'] else '.jpg'
                for image, info in zip(result['images'], result['meta']['outputs']):
                    stream = _encode(image, extension, 92)
                    target = output.new_page(width=info['page_width_pt'],
                                             height=info['page_height_pt'])
                    target.insert_image(target.rect, stream=stream, keep_proportion=False)
                    new_pages.append(next_new)
                    outputs.append({'original_page': current, 'new_page': next_new, **info})
                    next_new += 1
                page_map[current] = new_pages
                transforms.append({'page': current, 'new_pages': new_pages, **result['meta']})
                del image, result
                index += 1
                current += 1
                if index % 25 == 0:
                    fitz.TOOLS.store_shrink(75)
            else:
                end = current
                while end + 1 <= total and (end + 1) not in selected_set:
                    end += 1
                before = output.page_count
                output.insert_pdf(book, from_page=current - 1, to_page=end - 1, links=0)
                if output.page_count - before != end - current + 1:
                    raise ValueError('复制保留页时页数不一致')
                for original in range(current, end + 1):
                    page_map[original] = [next_new]
                    next_new += 1
                current = end + 1
        tell(94, '写入书签、链接与文档信息')
        mapped_toc = []
        for entry in toc:
            level, title, target = entry[0], entry[1], entry[2]
            if isinstance(target, int) and target in page_map:
                mapped_toc.append([level, title, page_map[target][0]])
            else:
                mapped_toc.append([level, title, target])
        if mapped_toc:
            output.set_toc(mapped_toc)
        keep = ('title', 'author', 'subject', 'keywords', 'creator', 'producer',
                'creationDate', 'modDate', 'trapped')
        output.set_metadata({key: metadata[key] for key in keep
                             if metadata.get(key) not in (None, '')})
        xmp_kept = False
        if xmp:
            try:
                output.set_xml_metadata(xmp)
                xmp_kept = True
            except Exception:
                xmp_kept = False
        labels_kept = False
        if page_labels:
            mapped_labels = []
            for label in page_labels:
                item = dict(label)
                start = int(item.get('startpage', 0))
                item['startpage'] = page_map.get(start + 1, [start + 1])[0] - 1
                mapped_labels.append(item)
            try:
                output.set_page_labels(mapped_labels)
                labels_kept = True
            except Exception:
                labels_kept = False
        restored_links = 0
        dropped_links = 0
        for original in range(1, total + 1):
            if original in selected_set:
                continue
            target_page = output[page_map[original][0] - 1]
            try:
                links = book[original - 1].get_links()
            except Exception:
                links = []
            for link in links:
                item = {key: value for key, value in link.items() if key not in ('xref', 'id')}
                if item.get('kind') == fitz.LINK_GOTO:
                    target = item.get('page', -1)
                    mapped = page_map.get(target + 1) if isinstance(target, int) else None
                    if not mapped:
                        dropped_links += 1
                        continue
                    item['page'] = mapped[0] - 1
                try:
                    target_page.insert_link(item)
                    restored_links += 1
                except Exception:
                    dropped_links += 1
        expected = sum(len(value) for value in page_map.values())
        if output.page_count != expected or next_new - 1 != expected:
            raise ValueError('新旧页号映射不一致')
        tell(96, '核对页号、书签与元数据')
        notes = _report_notes(opts, transforms, selected, len(outputs), expected,
                              page_labels, labels_kept, xmp, xmp_kept, dropped_links)
        report = {
            'original_page_count': total,
            'new_page_count': expected,
            'selected_pages': selected,
            'page_map': {str(number): page_map[number] for number in range(1, total + 1)},
            'options': opts,
            'transforms': transforms,
            'outputs': outputs,
            'bookmarks': len(mapped_toc),
            'links': {'restored': restored_links, 'dropped': dropped_links},
            'notes': notes,
        }
        tell(98, '保存处理后的 PDF')
        handle, temporary = tempfile.mkstemp(prefix='.preprocess-', suffix='.pdf',
                                             dir=str(destination.parent))
        os.close(handle)
        try:
            output.save(temporary, garbage=3, deflate=True)
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
        tell(100, '完成')
        return report
    finally:
        if output is not None:
            output.close()
        book.close()
