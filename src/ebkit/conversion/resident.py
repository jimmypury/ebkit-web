"""本机常驻 OCR 的资源探测、进程启动与 llama-server 协议。

只依赖标准库，供 :mod:`ebkit.conversion.ocr_model` 使用：

* :func:`probe_memory` 同时读取 ``/proc/meminfo`` 与 cgroup v1/v2 限制；
* :func:`spawn` 通过短 Python 启动器设置 ``PR_SET_PDEATHSIG`` 后 ``exec`` 原生进程，
  不在可能多线程的父进程里使用 ``preexec_fn``；
* :class:`ResidentServer` 只在回环地址启动 ``llama-server``，按引擎调用其本机 HTTP
  接口并负责回收进程与临时日志。
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

# 常驻推理的内存门槛：权重文件大小之外，再为 KV/计算缓冲与系统预留空间。
OVERHEAD_MB = 1536
RESERVE_MB = 1536
MIB = 1024 * 1024
LOOPBACK = '127.0.0.1'
CONTEXT = 4096
PREDICT = 1800

ENV_START_TIMEOUT = 'EBKIT_OCR_RESIDENT_START_TIMEOUT'
ENV_IDLE = 'EBKIT_OCR_RESIDENT_IDLE'
ENV_OVERHEAD = 'EBKIT_OCR_RESIDENT_OVERHEAD_MB'
ENV_RESERVE = 'EBKIT_OCR_RESIDENT_RESERVE_MB'

MEMINFO = '/proc/meminfo'
CGROUP = '/sys/fs/cgroup'
SELF_CGROUP = '/proc/self/cgroup'

# 在原生进程真正运行前由独立 Python 进程设置父进程死亡信号，并检查父进程是否已变化。
_LAUNCHER = """\
import ctypes, os, signal, sys
parent, binary = int(sys.argv[1]), sys.argv[2]
libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:
    os._exit(126)
if os.getppid() != parent:
    os._exit(125)
os.execv(binary, sys.argv[2:])
"""


class ResidentError(RuntimeError):
    """常驻服务启动或通信失败；调用方应回退短进程或报告错误。"""


class InferenceTimeout(TimeoutError):
    """单页常驻推理超过时限；调用方按临时失败处理。"""


def env_seconds(name, default, minimum=0.0):
    """读取以秒为单位的环境变量；非法值、负数或 NaN 回退默认值。"""
    try:
        value = float(os.environ.get(name, ''))
    except ValueError:
        return default
    if value != value or value < minimum:
        return default
    return value


def start_timeout_seconds():
    return env_seconds(ENV_START_TIMEOUT, 90.0, 0.1)


def idle_seconds():
    """空闲回收秒数；0 表示不自动回收（仍由 close/退出清理）。"""
    return env_seconds(ENV_IDLE, 120.0)


def supported():
    """当前系统能否使用本机常驻方案：路径含 pdeathsig 与回环 HTTP 的 Linux。"""
    return sys.platform.startswith('linux')


def _read(path):
    try:
        return Path(path).read_text(encoding='ascii', errors='ignore')
    except OSError:
        return None


def _number(path):
    text = _read(path)
    if text is None:
        return None
    try:
        return int(text.strip())
    except ValueError:
        return None


def _stats(path):
    values = {}
    for line in (_read(path) or '').splitlines():
        parts = line.split()
        if len(parts) == 2:
            try:
                values[parts[0]] = int(parts[1])
            except ValueError:
                continue
    return values


def _system_available(text):
    values = {}
    for line in (text or '').splitlines():
        if ':' not in line:
            continue
        key, value = line.split(':', 1)
        parts = value.split()
        if not parts:
            continue
        try:
            values[key.strip()] = int(parts[0]) * 1024
        except ValueError:
            continue
    if 'MemAvailable' in values:
        return values['MemAvailable']
    if 'MemFree' in values:
        return values.get('MemFree', 0) + values.get('Buffers', 0) + values.get('Cached', 0)
    return None


def _self_paths(text):
    v2, v1 = [], []
    for line in (text or '').splitlines():
        parts = line.split(':', 2)
        if len(parts) != 3:
            continue
        _, controllers, path = parts
        path = path.strip()
        if not path.startswith('/') or '..' in path.split('/'):
            continue
        if controllers == '':
            v2.append(path)
        elif 'memory' in controllers.split(','):
            v1.append(path)
    return v2, v1


def _cgroup_candidates(cgroup, self_text):
    """列出 cgroup v2 根、当前 cgroup 及其祖先，以及 v1 memory 对应目录。"""
    root = Path(cgroup)
    v2_paths, v1_paths = _self_paths(self_text)
    seen, dirs = set(), []

    def add(kind, folder):
        key = (kind, str(folder))
        if key not in seen:
            seen.add(key)
            dirs.append((kind, folder))

    add('v2', root)
    for path in v2_paths:
        parts = [part for part in path.split('/') if part]
        for index in range(1, len(parts) + 1):
            add('v2', root.joinpath(*parts[:index]))

    base = root / 'memory'
    add('v1', base)
    for path in v1_paths:
        parts = [part for part in path.split('/') if part]
        for index in range(1, len(parts) + 1):
            add('v1', base.joinpath(*parts[:index]))
    return dirs


def _headroom(kind, folder):
    if kind == 'v2':
        raw = _read(folder / 'memory.max')
        current = _number(folder / 'memory.current')
        if raw is None or current is None:
            return None
        raw = raw.strip()
        if raw == 'max':
            return None
        try:
            limit = int(raw)
        except ValueError:
            return None
        stats = _stats(folder / 'memory.stat')
        reclaim = stats.get('inactive_file', 0) + stats.get('slab_reclaimable', 0)
    else:
        limit = _number(folder / 'memory.limit_in_bytes')
        current = _number(folder / 'memory.usage_in_bytes')
        if limit is None or current is None:
            return None
        if limit >= 2 ** 60:
            return None
        stats = _stats(folder / 'memory.stat')
        reclaim = stats.get('total_inactive_file', 0) + stats.get('slab_reclaimable', 0)
    reclaim = max(0, min(reclaim, current))
    return limit, max(0, limit - current + reclaim)


@dataclass(frozen=True)
class Memory:
    """可用内存探测结果，单位均为字节；None 表示未获得对应信息。"""

    available: int | None
    system: int | None
    cgroup: int | None
    limit: int | None


def probe_memory(meminfo=None, cgroup=None, self_cgroup=None):
    """探测可用内存；同时受系统 MemAvailable 与所有有限 cgroup 限制约束。"""
    system = _system_available(_read(MEMINFO if meminfo is None else meminfo))
    cg_available, limit = None, None
    for kind, folder in _cgroup_candidates(CGROUP if cgroup is None else cgroup,
                                           _read(SELF_CGROUP if self_cgroup is None else self_cgroup) or ''):
        found = _headroom(kind, folder)
        if found is None:
            continue
        found_limit, room = found
        if limit is None or found_limit < limit:
            limit = found_limit
        if cg_available is None or room < cg_available:
            cg_available = room
    available = system
    if cg_available is not None:
        available = cg_available if available is None else min(available, cg_available)
    return Memory(available=available, system=system, cgroup=cg_available, limit=limit)


def _mb(name, default):
    try:
        value = int(os.environ.get(name, ''))
    except ValueError:
        return default * MIB
    return (value if value >= 0 else default) * MIB


def required_memory(weights_bytes):
    """权重之外预留推理缓冲与系统空间后的常驻内存门槛。"""
    return weights_bytes + _mb(ENV_OVERHEAD, OVERHEAD_MB) + _mb(ENV_RESERVE, RESERVE_MB)


def memory_allows(memory, weights_bytes):
    """可用内存未知或低于门槛时不启动常驻进程。"""
    return memory.available is not None and memory.available >= required_memory(weights_bytes)


def memory_notice(memory, weights_bytes):
    if memory.available is None:
        return '无法确认可用内存，未启动本机常驻推理，已使用短进程'
    need = required_memory(weights_bytes) / 2 ** 30
    have = memory.available / 2 ** 30
    return f'可用内存不足（需要约 {need:.1f} GB，当前可用约 {have:.1f} GB），未启动本机常驻推理，已使用短进程'


def spawn(args, *, cwd, env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL):
    """启动原生推理进程；Linux 上父进程退出时内核向子进程发送 SIGTERM。

    启动器是独立 Python 进程，不使用 ``preexec_fn``，避免多线程父进程在 fork 后死锁。
    父进程的锁文件描述符不会被继承（``close_fds``），父进程死亡后锁随之释放。
    """
    args = [str(item) for item in args]
    if not args:
        raise OSError('缺少要启动的运行程序')
    if sys.platform.startswith('linux'):
        if not sys.executable:
            raise OSError('缺少 Python 解释器，无法启动本机 OCR 进程')
        command = [sys.executable, '-I', '-S', '-c', _LAUNCHER, str(os.getpid()), *args]
    else:
        command = args
    options = {}
    if os.name == 'posix':
        options['start_new_session'] = True
    return subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=stdout, stderr=stderr, close_fds=True, **options)


def server_command(server, engine, model, projector, *, port, threads):
    """构造只在回环地址监听、禁止联网的 llama-server 命令。"""
    args = [str(server), '-m', str(model), '--mmproj', str(projector),
            '--host', LOOPBACK, '--port', str(port),
            '--offline', '--no-warmup', '--no-mmproj-offload', '-ngl', '0',
            '-t', str(threads), '--temp', '0', '-c', str(CONTEXT), '-n', str(PREDICT),
            '--no-webui', '--log-colors', 'off']
    if engine == 'glm-ocr':
        return args
    if engine == 'deepseek-ocr-2':
        return args + ['--chat-template', 'deepseek-ocr', '--flash-attn', 'off']
    raise ResidentError('不支持的常驻推理引擎')


class ResidentServer:
    """一个只监听回环地址的 llama-server 进程及其请求会话。"""

    def __init__(self, server, engine, model, projector, prompt, *, timeout, start_timeout):
        self.server = Path(server)
        self.engine = engine
        self.model = Path(model)
        self.projector = Path(projector)
        self.prompt = prompt
        self.timeout = timeout
        self.start_timeout = start_timeout
        self.process = None
        self.port = None
        self.marker = '<__media__>'
        self.token = secrets.token_urlsafe(32)

    def start(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((LOOPBACK, 0))
            self.port = probe.getsockname()[1]
        env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'LD_LIBRARY_PATH') if key in os.environ}
        env['LLAMA_MEDIA_MARKER'] = self.marker
        # 只允许本进程用随机口令调用回环服务；日志一律丢弃，不落盘请求或输出内容。
        env['LLAMA_API_KEY'] = self.token
        args = server_command(self.server, self.engine, self.model, self.projector, port=self.port,
                              threads=min(os.cpu_count() or 1, 6))
        self.process = spawn(args, cwd=None, env=env)
        try:
            self._wait_ready()
            props = self._json('GET', '/props', timeout=5.0)
            marker = props.get('media_marker') if isinstance(props, dict) else None
            if isinstance(marker, str) and marker:
                self.marker = marker
        except BaseException:
            self.stop()
            raise

    def _wait_ready(self):
        deadline = time.monotonic() + self.start_timeout
        while True:
            if self.process.poll() is not None:
                raise ResidentError('本机常驻推理服务启动失败')
            if time.monotonic() >= deadline:
                raise ResidentError('本机常驻推理服务启动超时')
            try:
                health = self._json('GET', '/health', timeout=1.0)
                if isinstance(health, dict) and health.get('status') == 'ok':
                    return
            except (ResidentError, InferenceTimeout):
                pass
            time.sleep(0.15)

    def _json(self, method, path, payload=None, timeout=None):
        timeout = self.timeout if timeout is None else timeout
        body = None if payload is None else json.dumps(payload).encode('utf-8')
        headers = {'Accept': 'application/json', 'Authorization': 'Bearer ' + self.token}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        started = time.monotonic()
        connection = http.client.HTTPConnection(LOOPBACK, self.port, timeout=timeout)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read(4_000_001)
            if len(raw) > 4_000_000:
                raise ResidentError('常驻推理返回内容过大')
            if response.status != 200:
                raise ResidentError('常驻推理请求失败')
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                raise ResidentError('常驻推理返回内容无效') from None
        except (ResidentError, InferenceTimeout):
            raise
        except TimeoutError:
            raise InferenceTimeout('常驻推理超时') from None
        except (OSError, http.client.HTTPException):
            raise ResidentError('常驻推理连接失败') from None
        finally:
            connection.close()
        if time.monotonic() - started > timeout:
            raise InferenceTimeout('常驻推理超时')
        return data

    def transcribe(self, image: bytes) -> str:
        if self.process is None or self.process.poll() is not None:
            raise ResidentError('本机常驻推理服务已退出')
        encoded = base64.b64encode(image).decode('ascii')
        if self.engine == 'glm-ocr':
            payload = {
                'model': 'local', 'stream': False, 'temperature': 0, 'max_tokens': PREDICT,
                'messages': [{'role': 'user', 'content': [
                    {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + encoded}},
                    {'type': 'text', 'text': self.prompt},
                ]}],
            }
            data = self._json('POST', '/v1/chat/completions', payload)
            try:
                content = data['choices'][0]['message']['content']
            except (KeyError, IndexError, TypeError):
                raise ResidentError('常驻推理返回内容无效') from None
        else:
            payload = {
                'prompt': {'prompt_string': self.marker + self.prompt, 'multimodal_data': [encoded]},
                'n_predict': PREDICT, 'temperature': 0, 'stream': False,
            }
            data = self._json('POST', '/completion', payload)
            content = data.get('content') if isinstance(data, dict) else None
        if not isinstance(content, str):
            raise ResidentError('常驻推理返回内容无效')
        return content

    def stop(self):
        """幂等回收常驻进程。"""
        process, self.process = self.process, None
        self.port = None
        if process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            pass
            except OSError:
                pass
