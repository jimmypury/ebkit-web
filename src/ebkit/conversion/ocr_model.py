"""Pinned optional GGUF pairs for offline document transcription via llama.cpp."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .models import ModelError


@dataclass(frozen=True)
class Bundle:
    name: str
    repo: str
    revision: str
    prompt: str
    files: tuple[tuple[str, int, str], ...]


BUNDLES = {
    'glm-ocr': Bundle('GLM-OCR', 'ggml-org/GLM-OCR-GGUF', '65a42de1148dbed2297e922b5dbc7d9b70c36578',
                      'Text Recognition:', (
        ('GLM-OCR-Q8_0.gguf', 950433408, '45bc244a6446aff850521dc41f18bc8d7105ad5f0c2c8c28af04e7cc4f4d50b1'),
        ('mmproj-GLM-OCR-Q8_0.gguf', 484403648, '9c4b58e33e316ed142eb5dcb41abec3844d3e6e5dc361ffb782c3fa9d175141f'),
    )),
    'deepseek-ocr-2': Bundle('DeepSeek-OCR 2', 'sabafallah/DeepSeek-OCR-2-GGUF',
                             'd08e5af400c64fa8a9b89b04ba373b600b02e05d', 'Free OCR.', (
        ('deepseek-ocr-2-Q4_K_M.gguf', 1950326688, '2b5625a1d649670fa4300a1ca139869850a86e9f3ad5b8e389e2133a210b139d'),
        ('mmproj-deepseek-ocr-2-q8_0.gguf', 512537792, '46efe1304f581869f3b067eb77b1151dc0daf32bc25ef644fc7d505f4153a545'),
    )),
}
ARCHIVE = 'llama-b13800-bin-ubuntu-x64.tar.gz'
ARCHIVE_SHA = '7c3d012802bdb004a4b0a07fdd750e6aff465504d827337c91697bec0888aa08'
CLI_SHA = '206b531fb3d4dcc665216818db1d5f82f266d8e2cb4a908523cc836e7f6cc189'


def root():
    return Path(os.getenv('EBKIT_OCR_DIR', '.ebkit-web/models/ocr')).resolve()


def runtime():
    custom = os.getenv('EBKIT_MTMD_CLI')
    path = Path(custom).resolve() if custom else root() / 'llama-b13800' / 'llama-mtmd-cli'
    if path.is_file() and os.access(path, os.X_OK) and (custom or _digest(path) == CLI_SHA):
        return path
    return None


def _digest(path):
    digest = hashlib.sha256()
    with path.open('rb') as file:
        for chunk in iter(lambda: file.read(2**20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _valid(path, size, sha, checksum):
    return (path.is_file() and path.stat().st_size == size and
            (not checksum or _digest(path) == sha))


def installed(engine, *, checksum=False):
    return all(_valid(root() / engine / filename, size, sha, checksum)
               for filename, size, sha in BUNDLES[engine].files)


def _fetch(url, target, size):
    import httpx

    # A partial download cannot be used for inference. Resume only a matching byte range.
    offset = target.stat().st_size if target.exists() else 0
    if offset >= size:
        offset = 0
    headers = {'Range': f'bytes={offset}-'} if offset else {}
    with httpx.stream('GET', url, headers=headers, timeout=120, follow_redirects=True) as response:
        response.raise_for_status()
        if response.status_code == 206:
            if not response.headers.get('Content-Range', '').startswith(f'bytes {offset}-'):
                raise ModelError('模型下载范围不一致')
        else:
            offset = 0
        with target.open('ab' if offset else 'wb') as file:
            for chunk in response.iter_bytes(2**20):
                if file.tell() + len(chunk) > size:
                    raise ModelError('下载文件超出预期大小')
                file.write(chunk)


def install(engine, source=None, endpoint='https://huggingface.co'):
    bundle = BUNDLES[engine]
    folder = root() / engine
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    pending = []
    for filename, size, sha in bundle.files:
        target = folder / filename
        if _valid(target, size, sha, True):
            continue
        partial = folder / (filename + '.partial')
        if _valid(partial, size, sha, True):
            pending.append((partial, target))
            continue
        if source:
            source_file = Path(source) / filename
            if not _valid(source_file, size, sha, True):
                raise ModelError(f'{filename} 校验失败')
            shutil.copyfile(source_file, partial)
        else:
            if endpoint == 'https://modelscope.cn':
                repo = '42ailab/DeepSeek-OCR-2-GGUF' if engine == 'deepseek-ocr-2' else bundle.repo
                url = f'{endpoint}/models/{repo}/resolve/master/{filename}'
            else:
                url = f'{endpoint}/{bundle.repo}/resolve/{bundle.revision}/{filename}'
            _fetch(url, partial, size)
        if not _valid(partial, size, sha, True):
            raise ModelError(f'{filename} 校验失败，原模型未变')
        pending.append((partial, target))
    for partial, target in pending:
        os.replace(partial, target)
    return folder


def install_runtime(archive=None):
    if platform.system() != 'Linux' or platform.machine() != 'x86_64':
        raise ModelError('请为本机单独安装 llama.cpp 并设置 EBKIT_MTMD_CLI')
    root().mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root()) as tmp:
        if archive is None:
            archive = Path(tmp) / ARCHIVE
            _fetch('https://github.com/ggml-org/llama.cpp/releases/download/b13800/' + ARCHIVE,
                   archive, 24876252)
        if _digest(archive) != ARCHIVE_SHA:
            raise ModelError('llama.cpp 运行包校验失败')
        # Only extract required binaries from the verified release; no archive-supplied paths.
        with tarfile.open(archive) as tar:
            folder = root() / 'llama-b13800'
            folder.mkdir(mode=0o700, exist_ok=True)
            for item in tar:
                name = Path(item.name).name
                if not (name == 'llama-mtmd-cli' or name.startswith('lib') and '.so' in name):
                    continue
                contents = tar.extractfile(item)
                if contents is None:
                    continue
                target = Path(tmp) / name
                with target.open('wb') as out:
                    shutil.copyfileobj(contents, out)
                target.chmod(0o700)
                os.replace(target, folder / name)
    return folder


@contextmanager
def _reserve_cpu(cli):
    """Avoid concurrent multi-GB model loads by a job, crop and test on the same host."""
    if os.name != 'posix':
        yield
        return
    import fcntl

    with cli.open('rb') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ModelError('本机专用 OCR 正在处理其他请求，请稍后重试') from None
        yield


class LocalTranscriber:
    """One short-lived native process per image. No service or remote weights at inference time."""
    def __init__(self, engine):
        self.engine = engine
        self.cli = runtime()
        if not self.cli or not installed(engine, checksum=True):
            raise ModelError('本地 OCR 运行程序或模型缺失、损坏，请运行 ebkit-ocr status')

    def __call__(self, image):
        bundle = BUNDLES[self.engine]
        model, projector = [root() / self.engine / name for name, _, _ in bundle.files]
        with _reserve_cpu(self.cli), tempfile.TemporaryDirectory(prefix='ebkit-ocr-') as tmp:
            path = Path(tmp) / 'input.jpg'
            path.write_bytes(image)
            args = [str(self.cli), '-m', str(model), '--mmproj', str(projector), '--image', str(path),
                    '-p', bundle.prompt, '--offline', '--no-warmup', '--no-mmproj-offload',
                    '-ngl', '0', '-t', str(min(os.cpu_count() or 1, 6)), '--temp', '0',
                    '--log-colors', 'off', '-c', '4096', '-n', '1800']
            if self.engine == 'deepseek-ocr-2':
                args.extend(['--chat-template', 'deepseek-ocr', '--flash-attn', 'off'])
            env = {k: os.environ[k] for k in ('PATH', 'SYSTEMROOT', 'LD_LIBRARY_PATH') if k in os.environ}
            try:
                result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, env=env,
                                        cwd=tmp, timeout=120, check=True)
                text = result.stdout.decode().strip()
            except subprocess.TimeoutExpired:
                raise ModelError('本地 OCR 超过 120 秒，请缩小选区或改用 RapidOCR') from None
            except (subprocess.SubprocessError, OSError, UnicodeError):
                raise ModelError('本地 OCR 推理失败，请检查运行时、模型或可用内存') from None
        if not text or len(text) > 65536 or any(ord(c) < 32 and c not in '\r\t\n' for c in text):
            raise ModelError('本地 OCR 未返回可用文字')
        return text


def main():
    import httpx

    parser = argparse.ArgumentParser(description='安装或检查本机 OCR 权重和 llama.cpp 运行程序')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status')
    rt = commands.add_parser('runtime')
    rt.add_argument('--archive', type=Path, help=ARCHIVE)
    cmd = commands.add_parser('install')
    cmd.add_argument('engine', choices=BUNDLES)
    choice = cmd.add_mutually_exclusive_group()
    choice.add_argument('--source', type=Path, help='本地 GGUF 文件所在的目录')
    choice.add_argument('--endpoint', default='https://huggingface.co',
                        choices=['https://huggingface.co', 'https://hf-mirror.com', 'https://modelscope.cn'])
    args = parser.parse_args()
    try:
        if args.command == 'runtime':
            print('运行程序已安装', install_runtime(args.archive))
        elif args.command == 'install':
            print('权重已校验', install(args.engine, args.source, args.endpoint))
        else:
            print(json.dumps({'runtime': bool(runtime()), 'verified': {
                k: installed(k, checksum=True) for k in BUNDLES}}, ensure_ascii=False))
    except (OSError, httpx.HTTPError, ModelError, tarfile.TarError) as exc:
        parser.exit(1, f'{exc if isinstance(exc, ModelError) else "安装或检查失败，请核对路径、网络与磁盘空间"}\n')


if __name__ == '__main__':
    main()
