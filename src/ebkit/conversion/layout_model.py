"""本地版面检测。显式安装校验过的 ONNX 权重，转换期间不下载、不加载第三方代码。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import fitz

PP = 'pp-doclayout-v3'
YOLO = 'doclayout-yolo'
MODELS = {
    PP: ('pp_doc_layout/pp_doc_layoutv3.onnx',
         '250dbad1dfb9e4983fab75e1bf5085cd56ec3f41d5c7d0f8623ec74856e7aa67', 130502330),
    YOLO: ('doclayout/doclayout_yolo_docstructbench_imgsz1024.onnx',
           '3b452baef10ecabd615491bc82cc4d49475fbc2cd7a8e535044f2c6bb28fb9fe', 75324621),
}
BASE = 'https://www.modelscope.cn/models/RapidAI/RapidLayout/resolve/v1.2.0/onnx/'


def weights(engine: str) -> Path:
    folder = Path(os.environ.get('EBKIT_LAYOUT_DIR', '.ebkit-web/models'))
    return folder / Path(MODELS[engine][0]).name


def verified(engine: str) -> bool:
    path = weights(engine)
    if not path.is_file() or path.stat().st_size != MODELS[engine][2]:
        return False
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest() == MODELS[engine][1]


def status(engine='auto'):
    installed = [key for key in MODELS if weights(key).is_file() and weights(key).stat().st_size == MODELS[key][2]]
    active = (installed or ['rules'])[0] if engine == 'auto' else engine if engine in installed else 'rules'
    return {'engine': engine, 'active': active, 'installed': installed}


def install(engine, source=None):
    target = weights(engine)
    if verified(engine):
        return target
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    model, digest, size = MODELS[engine]
    sha = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            def save(chunks):
                for chunk in chunks:
                    if f.tell() + len(chunk) > size:
                        raise ValueError('模型大小异常')
                    sha.update(chunk)
                    f.write(chunk)
            if source:
                with Path(source).open('rb') as stream:
                    save(iter(lambda: stream.read(1048576), b''))
            else:
                import httpx

                with httpx.stream('GET', BASE + model, follow_redirects=True, timeout=90) as response:
                    response.raise_for_status()
                    save(response.iter_bytes(1048576))
            if f.tell() != size or sha.hexdigest() != digest:
                raise ValueError('模型 SHA-256 校验失败，未安装')
            f.close()
            os.replace(tmp, target)
        finally:
            f.close()
            tmp.unlink(missing_ok=True)
    return target


def main():
    parser = argparse.ArgumentParser(description='安装或检查本地版面模型，转换时不联网下载')
    subs = parser.add_subparsers(dest='command', required=True)
    cmd = subs.add_parser('install')
    cmd.add_argument('engine', choices=MODELS)
    cmd.add_argument('--source', type=Path, help='从已有 ONNX 文件离线安装')
    subs.add_parser('status')
    args = parser.parse_args()
    if args.command == 'install':
        print('已校验并安装', install(args.engine, args.source))
    else:
        print(json.dumps({k: verified(k) for k in MODELS}))


@dataclass(frozen=True)
class Detection:
    label: str
    score: float
    box: fitz.Rect


class LayoutReader:
    """每本书一个 CPU 会话，模型异常时仅本次任务退回到本机规则。"""
    def __init__(self, engine: str, warnings: list[str]):
        self.pages = 0
        self.warnings = warnings
        self.engine = status(engine)['active']
        self.session = None
        if self.engine == 'rules':
            if engine != 'rules':
                warnings.append('未安装所选版面模型，已使用本地规则。')
            return
        try:
            import onnxruntime as ort

            if not verified(self.engine):
                raise ValueError('模型校验失败')
            opt = ort.SessionOptions()
            opt.intra_op_num_threads = min(4, os.cpu_count() or 1)
            opt.inter_op_num_threads = 1
            self.session = ort.InferenceSession(str(weights(self.engine)), opt, providers=['CPUExecutionProvider'])
            self.labels = self.session.get_modelmeta().custom_metadata_map['character'].splitlines()
        except Exception as exc:
            self._disable(exc)

    def _disable(self, exc):
        self.warnings.append(f'{self.engine} 第 {self.pages + 1} 页起不可用（{type(exc).__name__}），后续使用本地规则。')
        self.session = None
        if not self.pages:
            self.engine = 'rules'

    def detect(self, page, render):
        if self.session is None:
            return []
        try:
            result = self._predict(render(page, 1200), page.rect)
            self.pages += 1
            return result
        except Exception as exc:
            self._disable(exc)
            return []

    def _predict(self, pix, rect):
        import cv2
        import fitz
        import numpy as np

        rgb = np.frombuffer(pix.samples_mv, np.uint8).reshape(pix.height, pix.width, 3)
        w, h = rect.width, rect.height
        if self.engine == PP:
            image = cv2.resize(rgb, (800, 800), interpolation=cv2.INTER_CUBIC)
            feeds = {'image': image.astype(np.float32).transpose(2, 0, 1)[None] / 255,
                     'im_shape': np.float32([[800, 800]]), 'scale_factor': np.float32([[800/h, 800/w]])}
            rows, counts = self.session.run(['fetch_name_0', 'fetch_name_1'], feeds)
            raw = [(r[0], r[1], r[2:6]) for r in rows[:int(counts[0])]]
        else:
            scale = 1024 / max(w, h)
            ww, hh = max(1, round(w * scale)), max(1, round(h * scale))
            x, y = (1024 - ww) // 2, (1024 - hh) // 2
            image = np.full((1024, 1024, 3), 114, np.uint8)
            image[y:y+hh, x:x+ww] = cv2.resize(rgb, (ww, hh))
            rows = self.session.run(None, {'images': image.astype(np.float32).transpose(2, 0, 1)[None] / 255})[0][0]
            raw = [(r[5], r[4], (r[:4] - [x, y, x, y]) / scale) for r in rows if r[4] >= .35]
        normalized = {'plain text': 'text', 'title': 'paragraph_title', 'figure': 'image',
                      'figure_caption': 'figure_title', 'table_caption': 'figure_title',
                      'isolate_formula': 'display_formula', 'abstract': 'text'}
        result = []
        for idx, score, coords in sorted(raw, key=lambda item: -item[1]):
            if not (0 <= idx < len(self.labels) and .35 <= score <= 1 and np.isfinite(coords).all()):
                continue
            name = self.labels[int(idx)]
            name = normalized.get(name, name)
            box = fitz.Rect(*map(float, coords)) & rect
            if box.is_empty:
                continue
            if any((other.label == name or {name, other.label} <= {'image', 'chart'}) and
                   (other.box & box).get_area() > .80 * max(other.box.get_area(), box.get_area())
                   for other in result):
                continue
            result.append(Detection(name, float(score), box))
        return result


if __name__ == '__main__':
    main()
