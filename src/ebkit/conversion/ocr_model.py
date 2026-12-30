"""Pinned optional GGUF pairs for offline document transcription via llama.cpp."""
from __future__ import annotations

import argparse
import atexit
import errno
import hashlib
import json
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import resident
from .models import ModelError


class TemporaryModelError(ModelError):
    """临时占用或单页超时：只影响当前页，下一页应重新尝试原引擎。"""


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
SERVER_SHA = 'e84ce44eae210b497c639479df70cfd2d1f0c4fc0f0614df604714f21b12a490'
LOCK_WAIT = 20.0
INFERENCE_TIMEOUT = 120.0

_ACTIVE = weakref.WeakSet()
_CLOSED = '本地 OCR 会话已关闭'


@atexit.register
def _close_active():
    for transcriber in list(_ACTIVE):
        try:
            transcriber.close()
        except Exception:
            pass


def root():
    return Path(os.getenv('EBKIT_OCR_DIR', '.ebkit-web/models/ocr')).resolve()


def runtime():
    custom = os.getenv('EBKIT_MTMD_CLI')
    path = Path(custom).resolve() if custom else root() / 'llama-b13800' / 'llama-mtmd-cli'
    if path.is_file() and os.access(path, os.X_OK) and (custom or _digest(path) == CLI_SHA):
        return path
    return None


def llama_server():
    """经校验的固定运行包或部署者通过 EBKIT_LLAMA_SERVER 显式指定的常驻运行程序。"""
    custom = os.getenv('EBKIT_LLAMA_SERVER')
    path = Path(custom).resolve() if custom else root() / 'llama-b13800' / 'llama-server'
    if path.is_file() and os.access(path, os.X_OK) and (custom or _digest(path) == SERVER_SHA):
        return path
    return None


def resident_requested():
    """默认沿用安全的短进程；显式设置 EBKIT_OCR_RESIDENT=1 才尝试常驻。"""
    return os.getenv('EBKIT_OCR_RESIDENT', '').strip().lower() in ('1', 'true', 'yes', 'on')


def lock_wait_seconds():
    try:
        value = float(os.getenv('EBKIT_OCR_LOCK_WAIT', ''))
    except ValueError:
        return LOCK_WAIT
    return value if value == value and value >= 0 else LOCK_WAIT


def inference_timeout_seconds():
    try:
        value = float(os.getenv('EBKIT_OCR_TIMEOUT', ''))
    except ValueError:
        return INFERENCE_TIMEOUT
    return value if value == value and value > 0 else INFERENCE_TIMEOUT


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
            staged = {}
            for item in tar:
                name = Path(item.name).name
                if not (name in ('llama-mtmd-cli', 'llama-server') or name.startswith('lib') and '.so' in name):
                    continue
                contents = tar.extractfile(item)
                if contents is None:
                    continue
                target = Path(tmp) / name
                with target.open('wb') as out:
                    shutil.copyfileobj(contents, out)
                target.chmod(0o700)
                staged[name] = target
            cli, server = staged.get('llama-mtmd-cli'), staged.get('llama-server')
            if (cli is None or server is None or _digest(cli) != CLI_SHA
                    or _digest(server) != SERVER_SHA):
                raise ModelError('llama.cpp 运行包内容校验失败')
            folder.mkdir(mode=0o700, exist_ok=True)
            for name, target in staged.items():
                os.replace(target, folder / name)
    return folder


class _CpuLock:
    def __init__(self, handle):
        self._handle = handle

    def release(self):
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
                handle.close()


class _Cancelled(Exception):
    pass


def _acquire_cpu(cli, wait=None, cancelled=None):
    """跨进程互斥；有限等待后仍被占用则抛 TemporaryModelError。"""
    if os.name != 'posix':
        return _CpuLock(None)
    import fcntl

    wait = lock_wait_seconds() if wait is None else max(0.0, float(wait))
    deadline = time.monotonic() + wait
    delay = 0.05
    while True:
        if cancelled is not None and cancelled():
            raise _Cancelled()
        handle = cli.open('rb')
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            handle.close()
            if error.errno not in (errno.EAGAIN, errno.EACCES):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TemporaryModelError('本机专用 OCR 正在处理其他请求，请稍后重试') from None
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.25)
        except BaseException:
            handle.close()
            raise
        else:
            return _CpuLock(handle)


@contextmanager
def _reserve_cpu(cli):
    """Avoid concurrent multi-GB model loads by a job, crop and test on the same host."""
    lock = _acquire_cpu(cli)
    try:
        yield
    finally:
        lock.release()


def _invalid_output():
    error = ModelError('本地 OCR 未返回可用文字')
    error.empty_result = True
    return error


def _checked_text(text):
    if not text or len(text) > 65536 or any(ord(c) < 32 and c not in '\r\t\n' for c in text):
        raise _invalid_output()
    return text


def _timeout_error(timeout):
    return TemporaryModelError(f'本地 OCR 超过 {timeout:g} 秒，请缩小选区或改用 RapidOCR')


def _minimal_env():
    return {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'LD_LIBRARY_PATH') if key in os.environ}


def _short_args(cli, engine, model, projector, prompt, image, threads):
    args = [str(cli), '-m', str(model), '--mmproj', str(projector), '--image', str(image),
            '-p', prompt, '--offline', '--no-warmup', '--no-mmproj-offload',
            '-ngl', '0', '-t', str(threads), '--temp', '0', '--log-colors', 'off',
            '-c', '4096', '-n', '1800']
    if engine == 'deepseek-ocr-2':
        args.extend(['--chat-template', 'deepseek-ocr', '--flash-attn', 'off'])
    return args


class LocalTranscriber:
    """本机专用 GGUF OCR。

    默认每页一个短进程，和旧行为一致。显式启用 ``resident``（或环境变量
    ``EBKIT_OCR_RESIDENT=1``）且存在可用的 llama-server、内存与容器限制允许时，
    同一实例内复用常驻进程。常驻不可用或异常时退回短进程；单页超时抛
    :class:`TemporaryModelError`；缺失、校验损坏与非法输出抛普通 ``ModelError``。
    """

    def __init__(self, engine, *, resident=None):
        self.engine = engine
        bundle = BUNDLES[engine]
        self.cli = runtime()
        self._model, self._projector = [root() / engine / name for name, _, _ in bundle.files]
        self.prompt = bundle.prompt
        if not self.cli or not installed(engine, checksum=True):
            raise ModelError('本地 OCR 运行程序或模型缺失、损坏，请运行 ebkit-ocr status')
        self.resident_enabled = bool(resident) if resident is not None else resident_requested()
        self.last_path = None
        self.notice = ''
        self._closed = False
        self._resident_broken = False
        self._resident_reason = ''
        self._call_lock = threading.Lock()
        self._state = threading.Lock()
        self._server = None
        self._lock = None
        self._short = None
        self._timer = None
        self._generation = 0
        self._last_used = 0.0
        _ACTIVE.add(self)

    def __call__(self, image):
        with self._call_lock:
            if self._closed:
                raise ModelError(_CLOSED)
            self.last_path = None
            self.notice = self._resident_reason if self._resident_broken else ''
            if self.resident_enabled and not self._resident_broken:
                text = self._resident_attempt(image)
                if text is not None:
                    self.last_path = 'resident'
                    self._schedule_idle()
                    return text
            self.last_path = 'short'
            return self._short_call(image)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def close(self):
        """幂等回收常驻进程、进行中的短进程与本会话持有的锁。"""
        with self._state:
            self._closed = True
            self._generation += 1
            server, lock = self._server, self._lock
            self._server = None
            self._lock = None
            short = self._short
            timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        try:
            if server is not None:
                server.stop()
        finally:
            if lock is not None:
                lock.release()
        if short is not None and short.poll() is None:
            try:
                short.terminate()
                try:
                    short.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    short.kill()
                    try:
                        short.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
            except OSError:
                pass
        _ACTIVE.discard(self)

    def _resident_attempt(self, image):
        if self._server is None and not self._start_resident():
            return None
        self.last_path = 'resident'
        try:
            text = self._server.transcribe(image)
        except resident.InferenceTimeout:
            self._stop_resident()
            raise _timeout_error(inference_timeout_seconds()) from None
        except resident.ResidentError:
            self._stop_resident()
            self._break_resident('本机常驻推理异常，已改用短进程完成本次识别')
            return None
        return _checked_text(text.strip())

    def _break_resident(self, reason):
        self._resident_broken = True
        self._resident_reason = reason
        self.notice = reason

    def _acquire(self):
        try:
            return _acquire_cpu(self.cli, cancelled=lambda: self._closed)
        except _Cancelled:
            raise ModelError(_CLOSED) from None

    def _start_resident(self):
        if not resident.supported():
            self._break_resident('当前系统不支持本机常驻推理，已使用短进程')
            return False
        server_path = llama_server()
        if not server_path:
            self._break_resident('未找到可用的 llama-server 常驻运行程序，已使用短进程')
            return False
        weights = sum(size for _, size, _ in BUNDLES[self.engine].files)
        memory = resident.probe_memory()
        if not resident.memory_allows(memory, weights):
            self.notice = resident.memory_notice(memory, weights)
            return False
        lock = self._acquire()
        server = None
        keep = False
        try:
            if self._closed:
                raise ModelError(_CLOSED)
            memory = resident.probe_memory()
            if not resident.memory_allows(memory, weights):
                self.notice = resident.memory_notice(memory, weights)
                return False
            server = resident.ResidentServer(
                server_path, self.engine, self._model, self._projector, self.prompt,
                timeout=inference_timeout_seconds(), start_timeout=resident.start_timeout_seconds())
            try:
                server.start()
            except (resident.ResidentError, OSError):
                self._break_resident('本机常驻推理启动失败，已改用短进程')
                return False
            with self._state:
                if self._closed:
                    raise ModelError(_CLOSED)
                self._server = server
                self._lock = lock
                self._last_used = time.monotonic()
            keep = True
            return True
        finally:
            if not keep:
                if server is not None:
                    server.stop()
                lock.release()

    def _stop_resident(self):
        with self._state:
            server, lock = self._server, self._lock
            self._server = None
            self._lock = None
            self._generation += 1
            timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        try:
            if server is not None:
                server.stop()
        finally:
            if lock is not None:
                lock.release()

    def _schedule_idle(self):
        idle = resident.idle_seconds()
        with self._state:
            if self._server is None or idle <= 0:
                return
            self._last_used = time.monotonic()
            self._generation += 1
            generation = self._generation
            old, self._timer = self._timer, None
            timer = threading.Timer(idle, self._idle_expire, args=(generation,))
            timer.daemon = True
            self._timer = timer
        if old is not None:
            old.cancel()
        timer.start()

    def _idle_expire(self, generation):
        if not self._call_lock.acquire(blocking=False):
            return
        try:
            with self._state:
                idle = resident.idle_seconds()
                if self._closed or generation != self._generation or self._server is None:
                    return
                remaining = idle - (time.monotonic() - self._last_used)
                if remaining > 0:
                    timer = threading.Timer(remaining, self._idle_expire, args=(generation,))
                    timer.daemon = True
                    self._timer = timer
                    timer.start()
                    return
                server, lock = self._server, self._lock
                self._server = None
                self._lock = None
                self._timer = None
            try:
                server.stop()
            finally:
                lock.release()
        finally:
            self._call_lock.release()

    def _short_call(self, image):
        timeout = inference_timeout_seconds()
        lock = self._acquire()
        try:
            if self._closed:
                raise ModelError(_CLOSED)
            with tempfile.TemporaryDirectory(prefix='ebkit-ocr-') as tmp:
                path = Path(tmp) / 'input.jpg'
                path.write_bytes(image)
                args = _short_args(self.cli, self.engine, self._model, self._projector,
                                   self.prompt, path, min(os.cpu_count() or 1, 6))
                try:
                    process = resident.spawn(args, cwd=tmp, env=_minimal_env(), stdout=subprocess.PIPE)
                except OSError:
                    raise ModelError('本地 OCR 推理失败，请检查运行时、模型或可用内存') from None
                with self._state:
                    if self._closed:
                        process.kill()
                        process.wait()
                        raise ModelError(_CLOSED)
                    self._short = process
                try:
                    try:
                        stdout, _ = process.communicate(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            pass
                        if self._closed:
                            raise ModelError(_CLOSED) from None
                        raise _timeout_error(timeout) from None
                finally:
                    with self._state:
                        if self._short is process:
                            self._short = None
                if self._closed:
                    raise ModelError(_CLOSED)
                if process.returncode != 0:
                    raise ModelError('本地 OCR 推理失败，请检查运行时、模型或可用内存')
                try:
                    text = stdout.decode().strip()
                except UnicodeError:
                    raise ModelError('本地 OCR 推理失败，请检查运行时、模型或可用内存') from None
            return _checked_text(text)
        finally:
            lock.release()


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
            print(json.dumps({'runtime': bool(runtime()), 'server': bool(llama_server()), 'verified': {
                k: installed(k, checksum=True) for k in BUNDLES}}, ensure_ascii=False))
    except (OSError, httpx.HTTPError, ModelError, tarfile.TarError) as exc:
        parser.exit(1, f'{exc if isinstance(exc, ModelError) else "安装或检查失败，请核对路径、网络与磁盘空间"}\n')


if __name__ == '__main__':
    main()
