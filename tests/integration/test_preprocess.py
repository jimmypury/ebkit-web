"""图像预处理：选项校验、样张预览、按页替换与页号/书签/元数据映射。"""
from __future__ import annotations

import base64
import io
import json

import fitz
import pytest

np = pytest.importorskip('numpy')
cv2 = pytest.importorskip('cv2')
Image = pytest.importorskip('PIL.Image')

from ebkit.conversion import preprocess

EDGE = 1200
JPEG_PREFIX = 'data:image/jpeg;base64,'


# ------------------------------------------------------------------ helpers


def _canvas(width, height, color=(255, 255, 255)):
    return np.full((height, width, 3), color, dtype=np.uint8)


def _encode(image, extension='.png'):
    ok, buffer = cv2.imencode(extension, image)
    assert ok
    return buffer.tobytes()


def _add_image(doc, image, *, rotation=0):
    height, width = image.shape[:2]
    page = doc.new_page(width=width, height=height)
    page.insert_image(page.rect, stream=_encode(image))
    if rotation:
        page.set_rotation(rotation)
    return page


def _write_book(folder, images, **attributes):
    folder.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    for image in images:
        _add_image(doc, image)
    if attributes.get('toc'):
        doc.set_toc(attributes['toc'])
    if attributes.get('metadata'):
        doc.set_metadata(attributes['metadata'])
    if attributes.get('labels'):
        doc.set_page_labels(attributes['labels'])
    if attributes.get('xmp'):
        doc.set_xml_metadata(attributes['xmp'])
    doc.save(folder / 'book.pdf')
    doc.close()
    return folder


def _raw(url):
    assert url.startswith(JPEG_PREFIX)
    return base64.b64decode(url[len(JPEG_PREFIX):], validate=True)


def _decode(url):
    image = cv2.imdecode(np.frombuffer(_raw(url), np.uint8), cv2.IMREAD_COLOR)
    assert image is not None
    return image


def _mean(image):
    return image.reshape(-1, 3).mean(axis=0)


def _half_colors(width=600, height=400):
    image = _canvas(width, height)
    image[:, :width // 2] = (0, 0, 255)
    image[:, width // 2:] = (255, 0, 0)
    return image


def _text_page(width=800, height=1100, ccw=0.0):
    image = _canvas(width, height)
    for y in range(110, height - 90, 46):
        for x in range(90, width - 90, 15):
            cv2.rectangle(image, (x, y), (x + 8, y + 20), (20, 20, 20), -1)
    if ccw:
        matrix = cv2.getRotationMatrix2D((width / 2.0, height / 2.0), ccw, 1.0)
        image = cv2.warpAffine(image, matrix, (width, height), flags=cv2.INTER_LINEAR,
                               borderValue=(255, 255, 255))
    return image


def _row_variance(image):
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    profile = (gray < 128).sum(axis=1).astype(np.float64)
    return float(profile.var())


def _sag_curve(width=800, height=600):
    image = _canvas(width, height)
    xs = np.arange(20, width - 20)
    ys = (height / 2 + 120 * (1 - ((xs - (width - 1) / 2) / (width / 2)) ** 2)).astype(int)
    points = np.stack([xs, ys], axis=1).reshape(-1, 1, 2)
    cv2.polylines(image, [points], False, (0, 0, 0), 5)
    return image


def _sag(image):
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    dark = gray < 100
    columns = np.flatnonzero(dark.any(axis=0))
    centers = [np.flatnonzero(dark[:, column]).mean() for column in columns]
    centers = np.asarray(centers)
    return float(centers[len(centers) // 2] - (centers[0] + centers[-1]) / 2.0)


def _source_document(tmp_path):
    source = tmp_path / 'source.pdf'
    doc = fitz.open()
    image = _half_colors()
    page = doc.new_page(width=600, height=400)
    page.insert_image(page.rect, stream=_encode(image))
    doc.new_page(width=300, height=200).insert_text((20, 50), 'Page two text')
    page = doc.new_page(width=300, height=400)
    page.insert_image(page.rect, stream=_encode(_canvas(300, 400, (0, 180, 0))))
    doc.new_page(width=300, height=200).insert_text((20, 50), 'Page four text')
    doc.new_page(width=300, height=200).insert_text((20, 50), 'Page five text')
    doc[1].insert_link({'kind': fitz.LINK_GOTO, 'from': fitz.Rect(20, 80, 90, 100),
                        'page': 3, 'to': fitz.Point(10, 10)})
    doc[3].insert_link({'kind': fitz.LINK_URI, 'from': fitz.Rect(20, 80, 90, 100),
                        'uri': 'https://example.com'})
    doc.set_metadata({'title': '标题', 'author': '作者', 'subject': '主题',
                      'keywords': 'k1,k2', 'creator': 'ebkit', 'producer': 'test'})
    doc.set_toc([[1, '封面', 1], [1, '正文', 2], [2, '第三章', 3], [1, '附录', 5]])
    doc.set_page_labels([{'startpage': 0, 'style': 'D', 'firstpagenum': 1},
                         {'startpage': 4, 'prefix': 'App-', 'style': 'D', 'firstpagenum': 1}])
    doc.set_xml_metadata('<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF '
                         'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
                         '</rdf:RDF></x:xmpmeta>')
    doc.save(source)
    doc.close()
    return source


# ------------------------------------------------------------------ options


def test_validate_options_fills_defaults_and_normalizes():
    defaults = preprocess.validate_options({})
    assert defaults == {
        'deskew': False, 'auto_crop': False, 'denoise': False, 'background': False,
        'sharpen': False, 'grayscale': False, 'binarize': False, 'invert': False,
        'rotate': 0, 'angle': 0, 'brightness': 0, 'contrast': 100, 'edge': 2400,
        'split': 'none', 'split_at': 500, 'crop': [0, 0, 1000, 1000],
        'perspective': None, 'dewarp': 0,
    }
    raw = {
        'deskew': True, 'auto_crop': True, 'denoise': True, 'background': True,
        'sharpen': True, 'grayscale': True, 'binarize': True, 'invert': True,
        'rotate': 270.0, 'angle': -15, 'brightness': 100, 'contrast': 50, 'edge': 4000,
        'split': 'rtl', 'split_at': 100, 'crop': (10, 20, 900, 980),
        'perspective': ((100, 100), (900, 100), (900, 900), (100, 900)), 'dewarp': -100,
    }
    result = preprocess.validate_options(raw)
    assert result['rotate'] == 270 and isinstance(result['rotate'], int)
    assert result['crop'] == [10, 20, 900, 980]
    assert result['perspective'] == [[100, 100], [900, 100], [900, 900], [100, 900]]
    assert raw['crop'] == (10, 20, 900, 980)  # 不修改入参
    assert preprocess.validate_options({'angle': 5.5})['angle'] == 5.5
    defaults['crop'].append(1000)
    assert preprocess.validate_options({})['crop'] == [0, 0, 1000, 1000]


@pytest.mark.parametrize(('options', 'fragment'), [
    (None, '选项必须为对象'),
    ([], '选项必须为对象'),
    ('x', '选项必须为对象'),
    ({'gamma': 1}, '未知选项：gamma'),
    ({'deskew': 1}, 'deskew'),
    ({'sharpen': 'true'}, 'sharpen'),
    ({'rotate': 45}, 'rotate'),
    ({'rotate': 360}, 'rotate'),
    ({'angle': 15.1}, 'angle'),
    ({'angle': -15.1}, 'angle'),
    ({'angle': float('nan')}, 'angle'),
    ({'brightness': -101}, 'brightness'),
    ({'brightness': float('inf')}, 'brightness'),
    ({'contrast': 49}, 'contrast'),
    ({'contrast': 201}, 'contrast'),
    ({'edge': 1199}, 'edge'),
    ({'edge': 4001}, 'edge'),
    ({'edge': 2400.5}, 'edge'),
    ({'split': 'up'}, 'split'),
    ({'split_at': 99}, 'split_at'),
    ({'split_at': 901}, 'split_at'),
    ({'dewarp': 101}, 'dewarp'),
    ({'dewarp': -101}, 'dewarp'),
    ({'crop': [0, 0, 1000]}, 'crop'),
    ({'crop': [0, 0, 1001, 1000]}, 'crop'),
    ({'crop': [0, 0, 5, 1000]}, 'crop'),
    ({'crop': [0, 0, 1000, 'x']}, 'crop'),
    ({'crop': [0, 0, 1000, float('nan')]}, 'crop'),
    ({'perspective': [[0, 0], [1000, 0], [1000, 1000]]}, 'perspective'),
    ({'perspective': [[0, 0], [0, 1000], [1000, 1000], [1000, 0]]}, 'perspective'),
    ({'perspective': [[0, 0], [1000, 0], [0, 1000], [1000, 1000]]}, 'perspective'),
    ({'perspective': [[0, 0], [1000, 0], [1000, 1000], [0, float('nan')]]}, 'perspective'),
    ({'perspective': [[0, 0], [10, 0], [10, 10], [0, 10]]}, 'perspective'),
])
def test_validate_options_rejects_bad_input(options, fragment):
    with pytest.raises(ValueError) as error:
        preprocess.validate_options(options)
    message = str(error.value)
    assert fragment in message
    assert any('\u4e00' <= char <= '\u9fff' for char in message)


# ------------------------------------------------------------------ preview


def test_preview_returns_jpeg_data_urls_with_output_long_edge(tmp_path):
    image = _canvas(600, 800)
    cv2.rectangle(image, (150, 200), (450, 600), (20, 20, 20), -1)
    out = _write_book(tmp_path / 'out', [image])
    before = (out / 'book.pdf').read_bytes()
    result = preprocess.preview(out, 1, {'edge': EDGE})
    assert set(result) == {'images', 'notes', 'width', 'height'}
    assert result['notes'] == []
    assert len(result['images']) == 1
    decoded = _decode(result['images'][0])
    assert (result['width'], result['height']) == (900, 1200)
    assert decoded.shape == (1200, 900, 3)
    assert max(decoded.shape[:2]) == EDGE
    assert decoded[600, 450].mean() < 60
    assert decoded[20, 20].mean() > 230
    assert (out / 'book.pdf').read_bytes() == before


def test_preview_validates_page_options_and_file(tmp_path):
    out = _write_book(tmp_path / 'out', [_canvas(200, 300)])
    for page in (0, 2, '1', True, 1.0):
        with pytest.raises(ValueError) as error:
            preprocess.preview(out, page, {})
        assert '页码' in str(error.value)
    with pytest.raises(ValueError) as error:
        preprocess.preview(tmp_path / 'missing', 1, {})
    assert '找不到转换成品' in str(error.value)
    with pytest.raises(ValueError) as error:
        preprocess.preview(out, 1, {'gamma': 1})
    assert '未知选项' in str(error.value)


def test_preview_reads_display_orientation(tmp_path):
    image = _canvas(400, 250)
    image[:, :200] = (0, 0, 255)
    image[:, 200:] = (255, 0, 0)
    folder = tmp_path / 'out'
    folder.mkdir()
    doc = fitz.open()
    _add_image(doc, image, rotation=90)
    doc.save(folder / 'book.pdf')
    doc.close()
    result = preprocess.preview(folder, 1, {'edge': EDGE})
    decoded = _decode(result['images'][0])
    assert decoded.shape == (1200, 750, 3)
    assert _mean(decoded[:200])[2] > 200 and _mean(decoded[:200])[0] < 60
    assert _mean(decoded[-200:])[0] > 200 and _mean(decoded[-200:])[2] < 60


def test_preview_split_order_and_per_image_edge(tmp_path):
    out = _write_book(tmp_path / 'out', [_half_colors()])
    ltr = preprocess.preview(out, 1, {'edge': EDGE, 'split': 'ltr', 'split_at': 500})
    rtl = preprocess.preview(out, 1, {'edge': EDGE, 'split': 'rtl', 'split_at': 500})
    assert len(ltr['images']) == len(rtl['images']) == 2
    left, right = _decode(ltr['images'][0]), _decode(ltr['images'][1])
    assert left.shape == right.shape == (1200, 900, 3)
    assert _mean(left)[2] > 200 and _mean(left)[0] < 60
    assert _mean(right)[0] > 200 and _mean(right)[2] < 60
    assert _mean(_decode(rtl['images'][0]))[0] > 200
    assert _mean(_decode(rtl['images'][1]))[2] > 200
    assert (ltr['width'], ltr['height']) == (900, 1200)
    assert any('拆页' in note and '先左后右' in note for note in ltr['notes'])
    assert any('拆页' in note and '先右后左' in note for note in rtl['notes'])

    uneven = preprocess.preview(out, 1, {'edge': EDGE, 'split': 'ltr', 'split_at': 300})
    first, second = _decode(uneven['images'][0]), _decode(uneven['images'][1])
    assert first.shape == (1200, 540, 3)
    assert second.shape == (1143, 1200, 3)
    assert (uneven['width'], uneven['height']) == (540, 1200)
    assert any('300‰' in note for note in uneven['notes'])


def test_rotate_happens_before_split(tmp_path):
    image = _canvas(400, 200)
    image[:, :200] = (0, 0, 255)
    image[:, 200:] = (255, 0, 0)
    out = _write_book(tmp_path / 'out', [image])
    result = preprocess.preview(out, 1, {'edge': EDGE, 'rotate': 90, 'split': 'ltr',
                                         'split_at': 500})
    assert len(result['images']) == 2
    for url in result['images']:
        decoded = _decode(url)
        assert decoded.shape == (1200, 300, 3)
        assert _mean(decoded[:150])[2] > 200 and _mean(decoded[:150])[0] < 60
        assert _mean(decoded[-150:])[0] > 200 and _mean(decoded[-150:])[2] < 60


def test_crop_uses_original_coordinates_before_rotation(tmp_path):
    image = _canvas(400, 800)
    image[:, :200] = (0, 0, 255)
    image[:, 200:] = (255, 0, 0)
    out = _write_book(tmp_path / 'out', [image])
    cropped = preprocess.preview(out, 1, {'edge': EDGE, 'crop': [0, 0, 500, 1000]})
    decoded = _decode(cropped['images'][0])
    assert decoded.shape == (1200, 300, 3)
    assert _mean(decoded)[2] > 200 and _mean(decoded)[0] < 60
    turned = preprocess.preview(out, 1, {'edge': EDGE, 'crop': [0, 0, 500, 1000],
                                         'rotate': 90})
    turned_image = _decode(turned['images'][0])
    assert turned_image.shape == (300, 1200, 3)
    assert _mean(turned_image)[2] > 200 and _mean(turned_image)[0] < 60


def test_perspective_rectifies_quad_and_ignores_crop(tmp_path):
    image = _canvas(600, 600)
    cv2.rectangle(image, (110, 110), (170, 170), (0, 255, 0), -1)      # 左上：绿
    cv2.rectangle(image, (430, 110), (490, 170), (0, 0, 255), -1)      # 右上：红
    cv2.rectangle(image, (430, 430), (490, 490), (255, 0, 0), -1)      # 右下：蓝
    cv2.rectangle(image, (110, 430), (170, 490), (0, 255, 255), -1)    # 左下：黄
    out = _write_book(tmp_path / 'out', [image])
    quad = [[167, 167], [833, 167], [833, 833], [167, 833]]
    result = preprocess.preview(out, 1, {'edge': EDGE, 'perspective': quad})
    decoded = _decode(result['images'][0])
    assert decoded.shape == (1200, 1200, 3)
    top_left = _mean(decoded[100:140, 100:140])
    top_right = _mean(decoded[100:140, 1060:1100])
    bottom_right = _mean(decoded[1060:1100, 1060:1100])
    bottom_left = _mean(decoded[1060:1100, 100:140])
    assert top_left[1] > 200 and top_left[2] < 60 and top_left[0] < 60
    assert top_right[2] > 200 and top_right[1] < 60 and top_right[0] < 60
    assert bottom_right[0] > 200 and bottom_right[1] < 60 and bottom_right[2] < 60
    assert bottom_left[1] > 200 and bottom_left[2] > 200 and bottom_left[0] < 60

    ignored = preprocess.preview(out, 1, {'edge': EDGE, 'perspective': quad,
                                          'crop': [0, 0, 500, 500]})
    assert _decode(ignored['images'][0]).shape == (1200, 1200, 3)
    assert any('透视' in note and '裁边' in note for note in ignored['notes'])


def test_angle_rotates_clockwise(tmp_path):
    image = _canvas(400, 400)
    cv2.rectangle(image, (10, 10), (90, 90), (0, 0, 255), -1)
    out = _write_book(tmp_path / 'out', [image])

    def centroid(angle):
        decoded = _decode(preprocess.preview(out, 1, {'edge': EDGE, 'angle': angle})['images'][0])
        mask = (decoded[:, :, 2] > 180) & (decoded[:, :, 0] < 80) & (decoded[:, :, 1] < 80)
        ys, xs = np.nonzero(mask)
        return float(xs.mean()), float(ys.mean())

    zero_x, zero_y = centroid(0)
    plus_x, _ = centroid(5)
    _, minus_y = centroid(-5)
    assert plus_x > zero_x + 30    # 顺时针把左上标记带向右
    assert minus_y > zero_y + 30   # 逆时针把左上标记带向下


def test_deskew_estimates_skew_and_straightens_text(tmp_path):
    out = _write_book(tmp_path / 'out', [_text_page(ccw=4.0)])
    straight = preprocess.preview(out, 1, {'edge': EDGE})
    fixed = preprocess.preview(out, 1, {'edge': EDGE, 'deskew': True})
    assert _row_variance(_decode(fixed['images'][0])) > 2 * _row_variance(
        _decode(straight['images'][0]))
    assert any('自动去斜' in note and '4.0' in note and '顺时针校正' in note
               for note in fixed['notes'])


def test_deskew_reports_blank_page(tmp_path):
    out = _write_book(tmp_path / 'out', [_canvas(400, 500)])
    result = preprocess.preview(out, 1, {'edge': EDGE, 'deskew': True})
    assert any('未检测到明显倾斜' in note for note in result['notes'])


def test_dewarp_bends_curved_text_lines(tmp_path):
    out = _write_book(tmp_path / 'out', [_sag_curve()])
    base = _sag(_decode(preprocess.preview(out, 1, {'edge': EDGE})['images'][0]))
    lifted = _sag(_decode(preprocess.preview(out, 1, {'edge': EDGE, 'dewarp': 60})['images'][0]))
    pushed = _sag(_decode(preprocess.preview(out, 1, {'edge': EDGE, 'dewarp': -60})['images'][0]))
    assert lifted < base - 10
    assert pushed > base + 10


def test_auto_crop_removes_blank_page_margins(tmp_path):
    image = _canvas(800, 1100)
    for y in range(400, 700, 50):
        cv2.rectangle(image, (100, y), (700, y + 24), (20, 20, 20), -1)
    out = _write_book(tmp_path / 'out', [image])
    plain = preprocess.preview(out, 1, {'edge': EDGE})
    cropped = preprocess.preview(out, 1, {'edge': EDGE, 'auto_crop': True})
    assert (plain['width'], plain['height']) == (873, 1200)
    assert cropped['width'] == 1200
    assert 540 <= cropped['height'] <= 640
    assert any('自动裁边' in note and '保留' in note for note in cropped['notes'])

    blank = _write_book(tmp_path / 'blank', [_canvas(400, 300)])
    kept = preprocess.preview(blank, 1, {'edge': EDGE, 'auto_crop': True})
    assert (kept['width'], kept['height']) == (1200, 900)
    assert any('自动裁边' in note and '未找到' in note for note in kept['notes'])


def test_background_flattens_shadow_and_ghost(tmp_path):
    image = np.full((600, 800, 3), 245, np.uint8)
    for x in range(250):
        image[:, x] = (image[:, x] * (0.45 + 0.55 * (x / 250))).astype(np.uint8)
    for y in range(80, 520, 60):
        cv2.rectangle(image, (700, y), (770, y + 22), (225, 225, 225), -1)
    for y in range(240, 520, 70):
        cv2.rectangle(image, (280, y), (660, y + 26), (30, 30, 30), -1)
    out = _write_book(tmp_path / 'out', [image])
    plain = _decode(preprocess.preview(out, 1, {'edge': EDGE})['images'][0])
    fixed_result = preprocess.preview(out, 1, {'edge': EDGE, 'background': True})
    fixed = _decode(fixed_result['images'][0])
    assert plain.shape == fixed.shape == (900, 1200, 3)
    assert _mean(plain[430:470, 15:45])[0] < 200
    assert _mean(fixed[430:470, 15:45])[0] > 240
    assert _mean(fixed[430:470, 1125:1155])[0] > 240
    assert _mean(plain[125:145, 1060:1140])[0] < 240
    assert _mean(fixed[125:145, 1060:1140])[0] > 245
    assert _mean(fixed[360:390, 585:615])[0] < 80
    assert any('背景校正' in note for note in fixed_result['notes'])


def test_grayscale_binarize_and_invert_outputs(tmp_path):
    out = _write_book(tmp_path / 'out', [_text_page(600, 800)])
    color = _raw(preprocess.preview(out, 1, {'edge': EDGE})['images'][0])
    gray = _raw(preprocess.preview(out, 1, {'edge': EDGE, 'grayscale': True})['images'][0])
    binary = _raw(preprocess.preview(out, 1, {'edge': EDGE, 'binarize': True})['images'][0])
    inverted = _raw(preprocess.preview(out, 1, {'edge': EDGE, 'binarize': True,
                                               'invert': True})['images'][0])
    assert Image.open(io.BytesIO(color)).mode == 'RGB'
    assert Image.open(io.BytesIO(gray)).mode == 'L'
    levels = cv2.imdecode(np.frombuffer(binary, np.uint8), cv2.IMREAD_GRAYSCALE)
    negative = cv2.imdecode(np.frombuffer(inverted, np.uint8), cv2.IMREAD_GRAYSCALE)
    assert np.mean((levels > 60) & (levels < 200)) < 0.05
    assert np.mean(levels > 128) > 0.5
    assert np.mean(negative > 128) < 0.5
    assert abs(np.mean(negative > 128) - (1 - np.mean(levels > 128))) < 0.05


def test_invert_negates_colour(tmp_path):
    image = _canvas(200, 200)
    image[:, :100] = (0, 0, 255)
    image[:, 100:] = (255, 0, 0)
    out = _write_book(tmp_path / 'out', [image])
    decoded = _decode(preprocess.preview(out, 1, {'edge': EDGE, 'invert': True})['images'][0])
    left, right = _mean(decoded[:, :500]), _mean(decoded[:, 700:])
    assert left[0] > 200 and left[1] > 200 and left[2] < 60
    assert right[0] < 60 and right[1] > 200 and right[2] > 200


def test_brightness_and_contrast_adjust_levels(tmp_path):
    image = _canvas(200, 200, (100, 100, 100))
    out = _write_book(tmp_path / 'out', [image])

    def level(**options):
        decoded = _decode(preprocess.preview(out, 1, {'edge': EDGE, **options})['images'][0])
        return float(np.median(decoded[:, :, 0]))

    assert abs(level(brightness=20) - 151) <= 6
    assert abs(level(brightness=-20) - 49) <= 6
    assert abs(level(contrast=200) - 72.5) <= 6
    assert abs(level(contrast=50) - 113.75) <= 6


def test_denoise_reduces_scan_noise(tmp_path):
    rng = np.random.default_rng(7)
    noisy = np.clip(128 + rng.normal(0, 25, (600, 600)), 0, 255).astype(np.uint8)
    image = cv2.merge([noisy, noisy, noisy])
    out = _write_book(tmp_path / 'out', [image])

    def roughness(result):
        gray = cv2.cvtColor(_decode(result['images'][0]), cv2.COLOR_BGR2GRAY).astype(np.float32)
        return float(cv2.Laplacian(gray, cv2.CV_32F).var())

    plain = preprocess.preview(out, 1, {'edge': EDGE})
    cleaned = preprocess.preview(out, 1, {'edge': EDGE, 'denoise': True})
    assert roughness(cleaned) < 0.7 * roughness(plain)


def test_sharpen_increases_edge_contrast(tmp_path):
    image = _canvas(400, 300)
    image[:, :200] = (80, 80, 80)
    image[:, 200:] = (180, 180, 180)
    out = _write_book(tmp_path / 'out', [image])
    plain = _decode(preprocess.preview(out, 1, {'edge': EDGE})['images'][0])[:, :, 0].astype(np.int16)
    sharp = _decode(preprocess.preview(out, 1, {'edge': EDGE, 'sharpen': True})['images'][0])[:, :, 0].astype(np.int16)
    assert sharp[300:600, 596:600].min() < plain[300:600, 596:600].min() - 8
    assert sharp[300:600, 600:604].max() > plain[300:600, 600:604].max() + 8


# ------------------------------------------------------------------ prepare_pdf


def test_prepare_pdf_rewrites_selected_pages_and_maps_numbers(tmp_path):
    source = _source_document(tmp_path)
    original = source.read_bytes()
    destination = tmp_path / 'out' / 'fixed.pdf'
    options = {'edge': EDGE, 'split': 'ltr', 'split_at': 500}
    progress = []
    report = preprocess.prepare_pdf(source, destination, [3, 1], options,
                                    lambda percent, label: progress.append((percent, label)))
    assert source.read_bytes() == original
    with fitz.open(source) as check:
        assert check.page_count == 5

    blob = json.dumps(report, ensure_ascii=False, allow_nan=False)
    assert str(source) not in blob and str(destination) not in blob
    assert 'source' not in blob and 'destination' not in blob
    assert report['original_page_count'] == 5
    assert report['new_page_count'] == 7
    assert report['selected_pages'] == [1, 3]
    assert report['page_map'] == {'1': [1, 2], '2': [3], '3': [4, 5], '4': [6], '5': [7]}
    assert report['options'] == preprocess.validate_options(options)
    assert [item['page'] for item in report['transforms']] == [1, 3]
    assert [(item['original_page'], item['new_page']) for item in report['outputs']] == [
        (1, 1), (1, 2), (3, 4), (3, 5)]
    assert all(max(item['width'], item['height']) == EDGE for item in report['outputs'])
    assert [item['segment'] for item in report['outputs']] == ['left', 'right', 'left', 'right']
    assert report['notes'] and all(isinstance(note, str) and note for note in report['notes'])

    percentages = [percent for percent, _ in progress]
    assert percentages == sorted(percentages)
    assert progress[0][0] == 0 and progress[-1] == (100, '完成')
    assert all(isinstance(percent, int) and 0 <= percent <= 100
               and isinstance(label, str) and label for percent, label in progress)
    assert any('第 1 页' in label for _, label in progress)
    assert any('第 3 页' in label for _, label in progress)

    with fitz.open(destination) as fixed:
        assert fixed.page_count == 7
        assert fixed.get_toc() == [[1, '封面', 1], [1, '正文', 3], [2, '第三章', 4], [1, '附录', 7]]
        assert {key: fixed.metadata.get(key)
                for key in ('title', 'author', 'subject', 'keywords', 'creator')} == {
            'title': '标题', 'author': '作者', 'subject': '主题',
            'keywords': 'k1,k2', 'creator': 'ebkit'}
        assert fixed.get_xml_metadata().startswith('<x:xmpmeta')
        labels = fixed.get_page_labels()
        assert labels[0]['startpage'] == 0
        assert labels[1]['startpage'] == 6 and labels[1]['prefix'] == 'App-'
        assert fixed[0].get_text() == '' and fixed[1].get_text() == ''
        assert len(fixed[0].get_images()) == 1 and len(fixed[1].get_images()) == 1
        assert 'Page two text' in fixed[2].get_text()
        assert fixed[3].get_text() == '' and fixed[4].get_text() == ''
        assert len(fixed[3].get_images()) == 1 and len(fixed[4].get_images()) == 1
        assert 'Page four text' in fixed[5].get_text()
        assert 'Page five text' in fixed[6].get_text()
        for index, width in ((0, 300.0), (1, 300.0), (3, 150.0), (4, 150.0)):
            assert abs(fixed[index].rect.width - width) < 0.5
            assert abs(fixed[index].rect.height - 400.0) < 0.5
            assert fixed[index].rotation == 0
        assert abs(fixed[2].rect.width - 300.0) < 0.01
        assert abs(fixed[2].rect.height - 200.0) < 0.01
        goto = fixed[2].get_links()
        assert any(link['kind'] == fitz.LINK_GOTO and link['page'] == 5 for link in goto)
        uri = fixed[5].get_links()
        assert any(link['kind'] == fitz.LINK_URI and link['uri'] == 'https://example.com'
                   for link in uri)
        assert fixed[0].get_links() == [] and fixed[3].get_links() == []


def test_prepare_pdf_preserves_page_size_and_dpi(tmp_path):
    source = tmp_path / 'source.pdf'
    doc = fitz.open()
    doc.new_page(width=300, height=200).insert_text((20, 50), 'keep one')
    doc.new_page(width=300, height=200).insert_text((20, 50), 'replace me')
    doc.set_metadata({'title': '样本', 'author': '作者'})
    doc.save(source)
    doc.close()
    destination = tmp_path / 'fixed.pdf'
    report = preprocess.prepare_pdf(source, destination, [2], {'edge': EDGE})
    assert report['page_map'] == {'1': [1], '2': [2]}
    output = report['outputs'][0]
    assert (output['width'], output['height']) == (1200, 800)
    assert output['page_width_pt'] == 300.0 and output['page_height_pt'] == 200.0
    assert output['dpi'] == 288.0
    with fitz.open(destination) as fixed:
        assert fixed.page_count == 2
        assert 'keep one' in fixed[0].get_text()
        assert fixed[1].get_text() == ''
        assert abs(fixed[1].rect.width - 300.0) < 0.5
        assert abs(fixed[1].rect.height - 200.0) < 0.5
        assert len(fixed[1].get_images()) == 1


def test_preview_and_prepared_page_share_the_same_pixels(tmp_path):
    image = _canvas(500, 700)
    for y in range(80, 620, 40):
        cv2.rectangle(image, (60, y), (440, y + 14), (30, 30, 30), -1)
    out = _write_book(tmp_path / 'out', [image])
    options = {'edge': EDGE, 'sharpen': True, 'brightness': 12}
    shown = preprocess.preview(out, 1, options)
    destination = tmp_path / 'fixed.pdf'
    report = preprocess.prepare_pdf(out / 'book.pdf', destination, [1], options)
    output = report['outputs'][0]
    assert (shown['width'], shown['height']) == (output['width'], output['height'])
    with fitz.open(destination) as fixed:
        xref = fixed[0].get_images()[0][0]
        embedded = cv2.imdecode(np.frombuffer(fixed.extract_image(xref)['image'], np.uint8),
                                cv2.IMREAD_COLOR)
    assert _decode(shown['images'][0]).shape == embedded.shape
    difference = np.abs(_decode(shown['images'][0]).astype(np.int16)
                        - embedded.astype(np.int16)).mean()
    assert difference < 4


def test_prepare_pdf_rejects_bad_requests_without_touching_source(tmp_path):
    source = tmp_path / 'source.pdf'
    doc = fitz.open()
    doc.new_page(width=200, height=300).insert_text((20, 50), 'one')
    doc.new_page(width=200, height=300).insert_text((20, 50), 'two')
    doc.save(source)
    doc.close()
    original = source.read_bytes()
    destination = tmp_path / 'fixed.pdf'
    for pages in ([], [0], [3], ['1'], [True], '1', None):
        with pytest.raises(ValueError):
            preprocess.prepare_pdf(source, destination, pages, {})
        assert not destination.exists()
    with pytest.raises(ValueError) as error:
        preprocess.prepare_pdf(source, destination, [1], {'gamma': 1})
    assert '未知选项' in str(error.value)
    with pytest.raises(ValueError) as error:
        preprocess.prepare_pdf(source, source, [1], {})
    assert '不能与源 PDF' in str(error.value)
    with pytest.raises(ValueError) as error:
        preprocess.prepare_pdf(tmp_path / 'missing.pdf', destination, [1], {})
    assert '找不到源 PDF' in str(error.value)
    with pytest.raises(ValueError) as error:
        preprocess.prepare_pdf(source, tmp_path, [1], {})
    assert '目录' in str(error.value)
    with pytest.raises(ValueError) as error:
        preprocess.prepare_pdf(source, destination, [1], {}, progress='x')
    assert 'progress' in str(error.value)
    assert source.read_bytes() == original and not destination.exists()


def test_prepare_pdf_sorts_and_deduplicates_selected_pages(tmp_path):
    source = tmp_path / 'source.pdf'
    doc = fitz.open()
    for index in range(3):
        doc.new_page(width=200, height=300).insert_text((20, 50), f'page {index + 1}')
    doc.save(source)
    doc.close()
    report = preprocess.prepare_pdf(source, tmp_path / 'fixed.pdf', [3, 1, 3], {'edge': EDGE})
    assert report['selected_pages'] == [1, 3]
    assert report['page_map'] == {'1': [1], '2': [2], '3': [3]}


def test_split_preflight_rejects_over_page_limit(tmp_path, monkeypatch):
    source = tmp_path / 'source.pdf'
    doc = fitz.open()
    for index in range(5):
        doc.new_page(width=200, height=300).insert_text((20, 50), f'page {index + 1}')
    doc.save(source)
    doc.close()
    original = source.read_bytes()
    monkeypatch.setattr(preprocess, 'MAX_PAGES', 5)
    destination = tmp_path / 'over.pdf'
    with pytest.raises(ValueError) as error:
        preprocess.prepare_pdf(source, destination, [1], {'edge': EDGE, 'split': 'ltr'})
    assert '拆分后页数将达到 6 页' in str(error.value)
    assert not destination.exists() and source.read_bytes() == original
    report = preprocess.prepare_pdf(source, tmp_path / 'ok.pdf', [1], {'edge': EDGE})
    assert report['new_page_count'] == 5

    monkeypatch.setattr(preprocess, 'MAX_PAGES', 4)
    with pytest.raises(ValueError) as error:
        preprocess.prepare_pdf(source, tmp_path / 'too.pdf', [1], {'edge': EDGE})
    assert '页数超过 4 页上限' in str(error.value)


def test_render_pixels_are_bounded_for_large_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(preprocess, 'MAX_RENDER_PIXELS', 1_000_000)
    source = tmp_path / 'source.pdf'
    doc = fitz.open()
    doc.new_page(width=1500, height=1500).insert_text((100, 100), 'large page')
    doc.save(source)
    doc.close()
    destination = tmp_path / 'fixed.pdf'
    report = preprocess.prepare_pdf(source, destination, [1], {'edge': EDGE})
    rendered = report['transforms'][0]['rendered']
    assert 0 < rendered['width'] * rendered['height'] <= 1_000_000
    output = report['outputs'][0]
    assert max(output['width'], output['height']) == EDGE
    assert output['upscaled'] is True
    assert any('源分辨率不足' in note for note in report['notes'])
    with fitz.open(destination) as fixed:
        assert len(fixed[0].get_images()) == 1


def test_work_resolution_is_capped_after_rotation(tmp_path, monkeypatch):
    monkeypatch.setattr(preprocess, 'MAX_WORK_PIXELS', 300_000)
    out = _write_book(tmp_path / 'out', [_text_page(800, 800)])
    result = preprocess.preview(out, 1, {'edge': EDGE, 'angle': 12})
    assert any('限制工作分辨率' in note for note in result['notes'])
    decoded = _decode(result['images'][0])
    assert max(decoded.shape[:2]) == EDGE
    assert min(decoded.shape[:2]) >= 32


def test_extreme_page_geometry_is_rejected(tmp_path):
    source = tmp_path / 'huge.pdf'
    doc = fitz.open()
    doc.new_page(width=20000, height=20000)
    doc.save(source)
    doc.close()
    with pytest.raises(ValueError) as error:
        preprocess.prepare_pdf(source, tmp_path / 'huge-out.pdf', [1], {})
    assert '源页尺寸异常' in str(error.value)
