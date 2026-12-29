"""Local, bounded ONNX inference for the MIT-licensed Pix2Text-MFR-1.5 model."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import tempfile
import time
from pathlib import Path

MODEL = 'pix2text-mfr-1.5'
REVISION = '1cef9f0bdcd6a4c63df7de1311fb0894593340cc'
FILES = {
    'encoder_model.onnx': (87510770, '080a3f660f08bc9ebcacdd96e34be6b6400f8c7e62d7cd0dd8251badc37f610b'),
    'decoder_model.onnx': (32026253, '917deb98e91a0453c5f234f58a0f32f9fb037de8527c7eb4ed394daf9e692f2a'),
    'tokenizer.json': (113168, '4ffbeb2143e6a38324bb6111b7a8109530d38a076a8439aa5777535f0a32758a'),
}


class FormulaModelError(ValueError):
    pass


def model_dir():
    return Path(os.environ.get('EBKIT_FORMULA_DIR', '.ebkit-web/models')) / MODEL


def valid(path, *, checksum):
    size, digest = FILES[path.name]
    if not path.is_file() or path.stat().st_size != size:
        return False
    if not checksum:
        return True
    sha = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1048576), b''):
            sha.update(chunk)
    return sha.hexdigest() == digest


def installed(*, checksum=False):
    return all(valid(model_dir() / name, checksum=checksum) for name in FILES)


def install(source=None, endpoint='https://huggingface.co'):
    """Only the installer accesses the network. Validate the full bundle before publishing it."""
    folder = model_dir()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        pending = []
        for name, (size, _) in FILES.items():
            if valid(folder / name, checksum=True):
                continue
            target = Path(tmp) / name
            with target.open('xb') as f:
                if source:
                    with (Path(source) / name).open('rb') as src:
                        for chunk in iter(lambda: src.read(1048576), b''):
                            if f.tell() + len(chunk) > size:
                                raise FormulaModelError(f'{name} 大小错误')
                            f.write(chunk)
                else:
                    import httpx

                    url = f'{endpoint.rstrip("/")}/breezedeus/{MODEL}/resolve/{REVISION}/{name}'
                    with httpx.stream('GET', url, follow_redirects=True, timeout=120) as response:
                        response.raise_for_status()
                        for chunk in response.iter_bytes(1048576):
                            if f.tell() + len(chunk) > size:
                                raise FormulaModelError(f'{name} 大小错误')
                            f.write(chunk)
            if not valid(target, checksum=True):
                raise FormulaModelError(f'{name} 校验失败，保留原有模型')
            pending.append(target)
        for path in pending:
            os.replace(path, folder / path.name)
    return folder


def main():
    parser = argparse.ArgumentParser(description='安装和检查本机公式模型 Pix2Text-MFR-1.5')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status')
    command = commands.add_parser('install')
    command.add_argument('--source', type=Path, help='已下载的模型目录')
    command.add_argument('--endpoint', choices=['https://huggingface.co', 'https://hf-mirror.com'],
                         default='https://huggingface.co')
    args = parser.parse_args()
    if args.command == 'install':
        print('校验并安装完成', install(args.source, args.endpoint))
    else:
        print(json.dumps({'model': MODEL, 'verified': installed(checksum=True)}))


class FormulaReader:
    """One encoder/decoder pair per job. No Torch, remote code or implicit downloads."""
    def __init__(self):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        if not installed(checksum=True):
            raise FormulaModelError('请先安装或修复公式识别模型')
        options = ort.SessionOptions()
        options.intra_op_num_threads = min(3, os.cpu_count() or 1)
        options.inter_op_num_threads = 1
        options.add_session_config_entry('session.intra_op.allow_spinning', '0')
        self.encoder, self.decoder = [ort.InferenceSession(str(model_dir() / name), options,
                                                           providers=['CPUExecutionProvider'])
                                      for name in ('encoder_model.onnx', 'decoder_model.onnx')]
        self.tokenizer = Tokenizer.from_file(str(model_dir() / 'tokenizer.json'))

    def recognize(self, png: bytes):
        import numpy as np
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(png)) as image:
            gray = image.convert('L')
            if gray.getextrema()[1] - gray.getextrema()[0] < 30:
                raise FormulaModelError('选区内容为空或对比度过低')
            gray = ImageOps.autocontrast(gray)
            if np.mean(gray) < 110:
                gray = ImageOps.invert(gray)
            area = gray.point(lambda v: 255 if v < 190 else 0).getbbox()
            if not area:
                raise FormulaModelError('没有检测到公式笔画')
            gray = gray.crop(area)
            pad = max(3, round(min(gray.size) * .085))
            rgb = ImageOps.expand(gray, border=pad, fill=255).convert('RGB')
            pixels = np.asarray(rgb.resize((384, 384), Image.Resampling.BICUBIC), np.float32)
        tensor = (pixels.transpose(2, 0, 1)[None] / 127.5) - 1
        features = self.encoder.run(None, {'pixel_values': tensor})[0]
        history, probabilities = [1], []
        start = time.monotonic()
        for _ in range(384):
            inputs = {'input_ids': np.array([history], dtype=np.int64), 'encoder_hidden_states': features}
            logits = self.decoder.run(['logits'], inputs)[0][0, -1, :]
            token = int(logits.argmax())
            if token == 2:
                break
            if token in (0, 1, 3, 4) or not np.isfinite(logits).all():
                raise FormulaModelError('模型输出了无法解析的符号')
            probabilities.append(float(1 / np.exp(logits - logits[token]).sum()))
            history.append(token)
            if time.monotonic() - start > 20 or (len(history) > 48 and history[-16:] == history[-32:-16] == history[-48:-32]):
                raise FormulaModelError('公式过长或出现重复，请缩小选区或手动录入')
        else:
            raise FormulaModelError('公式超过识别长度限制')
        text = self.tokenizer.decode(history, skip_special_tokens=True).strip()
        if not text or not probabilities:
            raise FormulaModelError('模型没有返回公式')
        return text, round(float(np.exp(np.mean(np.log(np.maximum(probabilities, 1e-12))))), 4)


if __name__ == '__main__':
    main()
