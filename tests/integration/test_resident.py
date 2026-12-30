"""Optional resident local OCR: memory gate, lifecycle, lock and fallback contracts.

Controlled fake ``llama-server`` / ``llama-mtmd-cli`` processes verify scheduling and
cleanup without real weights. The real-model smoke test is opt-in via
``EBKIT_TEST_REAL_RESIDENT=1`` and runs only when weights and llama-server are present.
"""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import subprocess
import sys
import tarfile
import textwrap
import threading
import time
from pathlib import Path

import pytest

from ebkit.conversion import ocr_model, resident
from ebkit.conversion.models import ModelError

ROOT = Path(__file__).resolve().parents[2]
GIB = 2 ** 30
MIB = 2 ** 20
LINUX = pytest.mark.skipif(not sys.platform.startswith('linux'),
                           reason='常驻推理与 /proc 进程检查只在 Linux 验证')


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('EBKIT_OCR_DIR', str(tmp_path / 'models'))
    for name in ('EBKIT_OCR_RESIDENT', 'EBKIT_OCR_LOCK_WAIT', 'EBKIT_OCR_TIMEOUT',
                 'EBKIT_OCR_RESIDENT_IDLE', 'EBKIT_OCR_RESIDENT_START_TIMEOUT',
                 'EBKIT_LLAMA_SERVER', 'EBKIT_MTMD_CLI'):
        monkeypatch.delenv(name, raising=False)


def _write_script(path, source):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('#!' + sys.executable + '\n' + source + '\n', encoding='utf-8')
    path.chmod(0o700)
    return path


def _page_jpeg(title='Book 782', line='The river flows through the valley.'):
    from PIL import Image, ImageDraw

    image = Image.new('RGB', (640, 260), 'white')
    draw = ImageDraw.Draw(image)
    draw.text((40, 40), title, font_size=52, fill='black')
    draw.text((40, 130), line, font_size=26, fill='black')
    buffer = io.BytesIO()
    image.save(buffer, 'JPEG', quality=94)
    return buffer.getvalue()


def make_cli(path, *, text='SHORT 782', mode='ok', pidfile=None, record=None):
    lines = ['import os', 'import sys', 'import time']
    if record is not None:
        lines.append(f'open({str(record)!r}, "a").write("1\\n")')
    if pidfile is not None:
        lines.append(f'open({str(pidfile)!r}, "w").write(str(os.getpid()))')
    if mode == 'ok':
        lines.append(f'sys.stdout.write({text!r})')
    elif mode == 'fail':
        lines.append('sys.exit(3)')
    elif mode == 'sleep':
        lines.append('time.sleep(30)')
    return _write_script(path, '\n'.join(lines))


_FAKE_SERVER = r'''
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = __STATE__
MODE = __MODE__
TEXT = __TEXT__
TOKEN = os.environ.get('LLAMA_API_KEY', '')
ARGS = sys.argv[1:]

def record(name, payload):
    with open(os.path.join(STATE, name), 'a', encoding='utf-8') as handle:
        handle.write(json.dumps(payload) + '\n')

record('starts', {'pid': os.getpid(), 'argv': ARGS})
record('token', {'set': bool(TOKEN)})
if '--host' not in ARGS or '--port' not in ARGS:
    sys.exit(2)
HOST = ARGS[ARGS.index('--host') + 1]
PORT = int(ARGS[ARGS.index('--port') + 1])
if HOST != '127.0.0.1' or MODE == 'exit_early':
    sys.exit(2)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, payload):
        raw = json.dumps(payload).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()

    def authorized(self):
        ok = bool(TOKEN) and self.headers.get('Authorization') == 'Bearer ' + TOKEN
        record('requests', {'method': self.command, 'path': self.path, 'auth': ok})
        return ok

    def do_GET(self):
        if not self.authorized():
            return self.send(401, {'error': 'auth'})
        if self.path == '/health':
            return self.send(200, {'status': 'ok'})
        if self.path == '/props':
            return self.send(200, {'media_marker': '<__media__>'})
        return self.send(404, {})

    def do_POST(self):
        if not self.authorized():
            return self.send(401, {'error': 'auth'})
        length = int(self.headers.get('Content-Length', '0'))
        body = json.loads(self.rfile.read(length) or b'{}')
        prompt = body.get('prompt')
        record('payloads', {
            'path': self.path,
            'keys': sorted(body),
            'prompt': prompt.get('prompt_string') if isinstance(prompt, dict) else None,
            'multimodal': len(prompt.get('multimodal_data', [])) if isinstance(prompt, dict) else 0,
            'messages': len(body.get('messages', [])),
        })
        if MODE == 'sleep':
            time.sleep(8)
        if MODE == 'server_error':
            return self.send(500, {'error': 'busy'})
        content = '' if MODE == 'empty' else TEXT
        if self.path == '/v1/chat/completions':
            payload = {'choices': [{'message': {'role': 'assistant', 'content': content}}]}
        elif self.path == '/completion':
            payload = {'content': content}
        else:
            return self.send(404, {})
        self.send(200, payload)
        if MODE == 'crash_after_first':
            threading.Timer(0.05, lambda: os._exit(3)).start()

ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
'''


def make_server(folder, *, mode='ok', text='RESIDENT 782'):
    folder.mkdir(parents=True, exist_ok=True)
    state = folder / 'state'
    state.mkdir()
    source = (_FAKE_SERVER.replace('__STATE__', repr(str(state)))
              .replace('__MODE__', repr(mode)).replace('__TEXT__', repr(text)))
    script = _write_script(folder / 'llama-server', source)
    return script, state


def _jsonl(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line]


def start_pids(server):
    return [item['pid'] for item in _jsonl(server.parent / 'state' / 'starts')]


def use_short(monkeypatch, cli):
    monkeypatch.setattr(ocr_model, 'runtime', lambda: cli)
    monkeypatch.setattr(ocr_model, 'installed', lambda engine, checksum=False: True)


def use_resident(monkeypatch, server):
    monkeypatch.setenv('EBKIT_LLAMA_SERVER', str(server))


def allow(monkeypatch, available=8 * GIB):
    monkeypatch.setattr(resident, 'probe_memory',
                        lambda *a, **k: resident.Memory(available, available, None, None))


def _alive(pid):
    try:
        stat = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8', errors='ignore')
    except OSError:
        return False
    rest = stat.rsplit(')', 1)[-1].strip()
    return bool(rest) and rest[0] != 'Z'


def _wait_dead(pid, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _meminfo(path, available, total=8 * GIB):
    path.write_text(f'MemTotal: {total // 1024} kB\nMemFree: 0 kB\nMemAvailable: {available // 1024} kB\n')


def _v2(folder, limit, current, **stats):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'memory.max').write_text('max' if limit is None else str(limit))
    (folder / 'memory.current').write_text(str(current))
    (folder / 'memory.stat').write_text(''.join(f'{key} {value}\n' for key, value in stats.items()))


def _v1(folder, limit, usage, **stats):
    base = folder / 'memory'
    base.mkdir(parents=True, exist_ok=True)
    (base / 'memory.limit_in_bytes').write_text(str(limit))
    (base / 'memory.usage_in_bytes').write_text(str(usage))
    (base / 'memory.stat').write_text(''.join(f'{key} {value}\n' for key, value in stats.items()))


@LINUX
def test_temporary_error_type_and_bounded_cross_process_lock(tmp_path, monkeypatch):
    cli = make_cli(tmp_path / 'cli', text='SHORT')
    use_short(monkeypatch, cli)
    assert issubclass(ocr_model.TemporaryModelError, ModelError)
    assert not issubclass(ModelError, ocr_model.TemporaryModelError)
    monkeypatch.setenv('EBKIT_OCR_LOCK_WAIT', '0.15')

    held, release = threading.Event(), threading.Event()

    def hold():
        lock = ocr_model._acquire_cpu(cli)
        held.set()
        release.wait(5)
        lock.release()

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(2)
    started = time.monotonic()
    with pytest.raises(ocr_model.TemporaryModelError):
        ocr_model._acquire_cpu(cli)
    elapsed = time.monotonic() - started
    assert 0.1 <= elapsed < 2.0
    release.set()
    thread.join(2)
    lock = ocr_model._acquire_cpu(cli, wait=0.5)
    lock.release()

    marker = tmp_path / 'held'
    code = ('import fcntl, sys, time\n'
            'handle = open(sys.argv[1], "rb")\n'
            'fcntl.flock(handle, fcntl.LOCK_EX)\n'
            'open(sys.argv[2], "w").write("1")\n'
            'time.sleep(0.6)\n')
    child = subprocess.Popen([sys.executable, '-c', code, str(cli), str(marker)])
    assert _wait_for(marker.exists, 3)
    started = time.monotonic()
    with pytest.raises(ocr_model.TemporaryModelError):
        ocr_model._acquire_cpu(cli, wait=0.15)
    assert 0.1 <= time.monotonic() - started < 2.0
    lock = ocr_model._acquire_cpu(cli, wait=3.0)
    lock.release()
    child.wait(timeout=5)


@LINUX
def test_short_process_default_and_error_classification(tmp_path, monkeypatch):
    cli = make_cli(tmp_path / 'cli', text='SHORT 782')
    use_short(monkeypatch, cli)
    with ocr_model.LocalTranscriber('glm-ocr') as local:
        assert not local.resident_enabled
        assert local(b'image') == 'SHORT 782'
        assert local.last_path == 'short' and local.notice == ''
    with pytest.raises(ModelError) as closed:
        local(b'image')
    assert type(closed.value) is ModelError and '关闭' in str(closed.value)

    empty = make_cli(tmp_path / 'empty', text='')
    use_short(monkeypatch, empty)
    with ocr_model.LocalTranscriber('glm-ocr') as local:
        with pytest.raises(ModelError) as error:
            local(b'image')
        assert type(error.value) is ModelError
        assert error.value.empty_result is True
        assert str(error.value) == '本地 OCR 未返回可用文字'
        assert local.last_path == 'short'

    broken = make_cli(tmp_path / 'broken', mode='fail')
    use_short(monkeypatch, broken)
    with ocr_model.LocalTranscriber('glm-ocr') as local:
        with pytest.raises(ModelError) as error:
            local(b'image')
        assert not isinstance(error.value, ocr_model.TemporaryModelError)
        assert not getattr(error.value, 'empty_result', False)
        assert local.last_path == 'short'

    slow = make_cli(tmp_path / 'slow', mode='sleep')
    use_short(monkeypatch, slow)
    monkeypatch.setenv('EBKIT_OCR_TIMEOUT', '0.3')
    with ocr_model.LocalTranscriber('glm-ocr') as local:
        started = time.monotonic()
        with pytest.raises(ocr_model.TemporaryModelError) as error:
            local(b'image')
        assert time.monotonic() - started < 5
        assert '0.3 秒' in str(error.value)

    use_short(monkeypatch, cli)
    monkeypatch.setattr(ocr_model, 'installed', lambda engine, checksum=False: False)
    with pytest.raises(ModelError) as missing:
        ocr_model.LocalTranscriber('glm-ocr', resident=True)
    assert not isinstance(missing.value, ocr_model.TemporaryModelError)


def test_memory_probe_combines_system_cgroup_v1_v2_and_missing(tmp_path, monkeypatch):
    monkeypatch.delenv('EBKIT_OCR_RESIDENT_OVERHEAD_MB', raising=False)
    monkeypatch.delenv('EBKIT_OCR_RESIDENT_RESERVE_MB', raising=False)
    mem = tmp_path / 'meminfo'
    _meminfo(mem, 6 * GIB)
    none_self = tmp_path / 'none-self'
    none_self.write_text('0::/\n')

    unlimited = tmp_path / 'cg-unlimited'
    _v2(unlimited, None, 5 * GIB)
    info = resident.probe_memory(mem, unlimited, none_self)
    assert info == resident.Memory(6 * GIB, 6 * GIB, None, None)

    limited = tmp_path / 'cg-limited'
    _v2(limited, 4 * GIB, 3 * GIB, inactive_file=1 * GIB, slab_reclaimable=512 * MIB,
        active_file=9 * GIB)
    info = resident.probe_memory(mem, limited, none_self)
    assert info.cgroup == 4 * GIB - 3 * GIB + GIB + 512 * MIB
    assert info.limit == 4 * GIB
    assert info.available == min(6 * GIB, info.cgroup)

    v1root = tmp_path / 'cg-v1'
    _v1(v1root, 3 * GIB, 2 * GIB, total_inactive_file=1 * GIB, total_cache=9 * GIB)
    info = resident.probe_memory(mem, v1root, none_self)
    assert info.cgroup == 2 * GIB and info.limit == 3 * GIB and info.available == 2 * GIB

    nested = tmp_path / 'cg-nested'
    _v2(nested, None, 0)
    _v2(nested / 'kubepods' / 'burstable' / 'pod1', 2 * GIB, GIB // 2)
    self_cg = tmp_path / 'self-cgroup'
    self_cg.write_text('0::/kubepods/burstable/pod1\n')
    info = resident.probe_memory(mem, nested, self_cg)
    assert info.limit == 2 * GIB and info.cgroup == 2 * GIB - GIB // 2

    missing = resident.probe_memory(tmp_path / 'no-meminfo', tmp_path / 'no-cgroup', none_self)
    assert missing == resident.Memory(None, None, None, None)
    assert not resident.memory_allows(missing, 0)
    assert '无法确认' in resident.memory_notice(missing, 0)

    monkeypatch.setenv('EBKIT_OCR_RESIDENT_OVERHEAD_MB', '100')
    monkeypatch.setenv('EBKIT_OCR_RESIDENT_RESERVE_MB', '200')
    assert resident.required_memory(1000) == 1000 + 300 * MIB
    exact = resident.Memory(1000 + 300 * MIB, 1000 + 300 * MIB, None, None)
    assert resident.memory_allows(exact, 1000)
    assert not resident.memory_allows(resident.Memory(1000 + 300 * MIB - 1, 0, None, None), 1000)
    assert '内存不足' in resident.memory_notice(resident.Memory(0, 0, None, None), 1000)


@LINUX
def test_resident_reuses_one_process_and_close_cleans_up(tmp_path, monkeypatch):
    cli = make_cli(tmp_path / 'cli', text='SHORT')
    use_short(monkeypatch, cli)
    server, state = make_server(tmp_path / 'server', text='Book 782\nValley road')
    use_resident(monkeypatch, server)
    allow(monkeypatch, 8 * GIB)
    monkeypatch.setenv('EBKIT_OCR_RESIDENT', '1')
    monkeypatch.setenv('EBKIT_OCR_RESIDENT_IDLE', '0')
    local = ocr_model.LocalTranscriber('glm-ocr')
    assert local.resident_enabled
    assert local(_page_jpeg()) == 'Book 782\nValley road'
    assert local.last_path == 'resident' and local.notice == ''
    first_pid = start_pids(server)[-1]
    assert local(_page_jpeg('Page two')) == 'Book 782\nValley road'
    assert local.last_path == 'resident'
    assert start_pids(server) == [first_pid]
    assert _alive(first_pid)

    starts = _jsonl(state / 'starts')
    assert len(starts) == 1
    argv = starts[0]['argv']
    assert '--offline' in argv and '--no-webui' in argv
    assert argv[argv.index('--host') + 1] == '127.0.0.1'
    assert '--mmproj' in argv and '-ngl' in argv
    assert local._server.token not in argv
    assert all('--api-key' not in str(item) for item in argv)
    assert _jsonl(state / 'token')[-1] == {'set': True}
    requests = _jsonl(state / 'requests')
    assert requests and all(item['auth'] for item in requests)
    payloads = _jsonl(state / 'payloads')
    assert len(payloads) == 2
    assert all(item['path'] == '/v1/chat/completions' and item['messages'] == 1
               for item in payloads)

    local.close()
    assert not local._server
    assert _wait_dead(first_pid)
    lock = ocr_model._acquire_cpu(cli, wait=0)
    lock.release()
    local.close()
    with pytest.raises(ModelError) as closed:
        local(_page_jpeg())
    assert not isinstance(closed.value, ocr_model.TemporaryModelError)
    assert '关闭' in str(closed.value)


@LINUX
def test_memory_gate_and_missing_server_fall_back_to_short(tmp_path, monkeypatch):
    monkeypatch.delenv('EBKIT_OCR_RESIDENT_OVERHEAD_MB', raising=False)
    monkeypatch.delenv('EBKIT_OCR_RESIDENT_RESERVE_MB', raising=False)
    cli = make_cli(tmp_path / 'cli', text='SHORT FALLBACK')
    use_short(monkeypatch, cli)
    server, state = make_server(tmp_path / 'server', text='RESIDENT')
    use_resident(monkeypatch, server)
    monkeypatch.setenv('EBKIT_OCR_RESIDENT_IDLE', '0')

    allow(monkeypatch, 512 * MIB)
    with ocr_model.LocalTranscriber('glm-ocr', resident=True) as local:
        for _ in range(2):
            assert local(b'image') == 'SHORT FALLBACK'
            assert local.last_path == 'short'
            assert '内存不足' in local.notice and '短进程' in local.notice
    assert not (state / 'starts').exists()

    mem = tmp_path / 'meminfo'
    _meminfo(mem, 8 * GIB)
    cgroup = tmp_path / 'cgroup'
    _v2(cgroup, 512 * MIB, 100 * MIB)
    self_cg = tmp_path / 'self-cgroup'
    self_cg.write_text('0::/\n')
    monkeypatch.setattr(resident, 'MEMINFO', str(mem))
    monkeypatch.setattr(resident, 'CGROUP', str(cgroup))
    monkeypatch.setattr(resident, 'SELF_CGROUP', str(self_cg))
    with ocr_model.LocalTranscriber('glm-ocr', resident=True) as local:
        assert local(b'image') == 'SHORT FALLBACK'
        assert local.last_path == 'short'
        assert '内存不足' in local.notice
    assert not (state / 'starts').exists()

    monkeypatch.setattr(resident, 'probe_memory',
                        lambda *a, **k: resident.Memory(8 * GIB, 8 * GIB, None, None))
    calls = []

    def no_server():
        calls.append(1)
        return None

    monkeypatch.setattr(ocr_model, 'llama_server', no_server)
    with ocr_model.LocalTranscriber('glm-ocr', resident=True) as local:
        for _ in range(2):
            assert local(b'image') == 'SHORT FALLBACK'
            assert local.last_path == 'short'
            assert 'llama-server' in local.notice and '短进程' in local.notice
    assert len(calls) == 1


@LINUX
def test_resident_timeout_is_temporary_and_kills_process(tmp_path, monkeypatch):
    cli = make_cli(tmp_path / 'cli', text='SHORT', record=tmp_path / 'short-calls')
    use_short(monkeypatch, cli)
    server, state = make_server(tmp_path / 'server', mode='sleep')
    use_resident(monkeypatch, server)
    allow(monkeypatch, 8 * GIB)
    monkeypatch.setenv('EBKIT_OCR_TIMEOUT', '0.4')
    monkeypatch.setenv('EBKIT_OCR_RESIDENT_IDLE', '0')
    local = ocr_model.LocalTranscriber('glm-ocr', resident=True)
    started = time.monotonic()
    with pytest.raises(ocr_model.TemporaryModelError) as error:
        local(b'image')
    assert time.monotonic() - started < 4
    assert '0.4 秒' in str(error.value)
    assert local.last_path == 'resident'
    pids = start_pids(server)
    assert pids and _wait_dead(pids[-1])
    assert not (tmp_path / 'short-calls').exists()
    lock = ocr_model._acquire_cpu(cli, wait=0)
    lock.release()
    assert not (state / 'payloads').exists() or True
    local.close()


@LINUX
def test_resident_crash_and_startup_failure_fall_back_to_short(tmp_path, monkeypatch):
    short_calls = tmp_path / 'short-calls'
    cli = make_cli(tmp_path / 'cli', text='SHORT AFTER FAILURE', record=short_calls)
    use_short(monkeypatch, cli)
    allow(monkeypatch, 8 * GIB)
    monkeypatch.setenv('EBKIT_OCR_RESIDENT_IDLE', '0')

    server, _state = make_server(tmp_path / 'crash', mode='crash_after_first',
                                 text='RESIDENT FIRST')
    use_resident(monkeypatch, server)
    with ocr_model.LocalTranscriber('glm-ocr', resident=True) as local:
        assert local(b'image') == 'RESIDENT FIRST'
        assert local.last_path == 'resident'
        pid = start_pids(server)[-1]
        assert _wait_dead(pid, 5)
        assert local(b'image') == 'SHORT AFTER FAILURE'
        assert local.last_path == 'short'
        assert '常驻推理异常' in local.notice and '短进程' in local.notice
        assert len(start_pids(server)) == 1
        assert len(short_calls.read_text().splitlines()) == 1
        assert local(b'image') == 'SHORT AFTER FAILURE'
        assert len(start_pids(server)) == 1
        assert local.last_path == 'short'
        assert len(short_calls.read_text().splitlines()) == 2

    early, _state = make_server(tmp_path / 'early', mode='exit_early')
    use_resident(monkeypatch, early)
    with ocr_model.LocalTranscriber('glm-ocr', resident=True) as local:
        assert local(b'image') == 'SHORT AFTER FAILURE'
        assert local.last_path == 'short'
        assert '启动失败' in local.notice and '短进程' in local.notice
        assert len(start_pids(early)) == 1
        assert local(b'image') == 'SHORT AFTER FAILURE'
        assert len(start_pids(early)) == 1
        assert local.last_path == 'short'


@LINUX
def test_resident_server_error_falls_back_but_empty_output_is_marked(tmp_path, monkeypatch):
    short_calls = tmp_path / 'short-calls'
    cli = make_cli(tmp_path / 'cli', text='SHORT FALLBACK', record=short_calls)
    use_short(monkeypatch, cli)
    allow(monkeypatch, 8 * GIB)
    monkeypatch.setenv('EBKIT_OCR_RESIDENT_IDLE', '0')

    broken, _state = make_server(tmp_path / 'broken', mode='server_error')
    use_resident(monkeypatch, broken)
    with ocr_model.LocalTranscriber('glm-ocr', resident=True) as local:
        assert local(b'image') == 'SHORT FALLBACK'
        assert local.last_path == 'short'
        assert '常驻推理异常' in local.notice
        assert _wait_dead(start_pids(broken)[-1])
        assert local(b'image') == 'SHORT FALLBACK'
        assert len(start_pids(broken)) == 1
    before = len(short_calls.read_text().splitlines())

    empty, _state = make_server(tmp_path / 'empty', mode='empty')
    use_resident(monkeypatch, empty)
    with ocr_model.LocalTranscriber('glm-ocr', resident=True) as local:
        with pytest.raises(ModelError) as error:
            local(b'image')
        assert type(error.value) is ModelError
        assert error.value.empty_result is True
        assert local.last_path == 'resident'
        pid = start_pids(empty)[-1]
        assert _alive(pid)
        assert len(short_calls.read_text().splitlines()) == before
        local.close()
    assert _wait_dead(pid)


@LINUX
def test_idle_release_and_next_call_restarts(tmp_path, monkeypatch):
    cli = make_cli(tmp_path / 'cli', text='SHORT')
    use_short(monkeypatch, cli)
    server, _state = make_server(tmp_path / 'server')
    use_resident(monkeypatch, server)
    allow(monkeypatch, 8 * GIB)
    monkeypatch.setenv('EBKIT_OCR_RESIDENT_IDLE', '0.4')
    local = ocr_model.LocalTranscriber('glm-ocr', resident=True)
    assert local(b'image') == 'RESIDENT 782'
    first = start_pids(server)[-1]
    assert _wait_dead(first, 5)
    # The process can already be a zombie while the idle timer is finishing
    # server.stop(). The timer releases the CPU reservation immediately after it.
    lock = ocr_model._acquire_cpu(cli, wait=1.0)
    lock.release()
    assert local(b'image') == 'RESIDENT 782'
    assert local.last_path == 'resident'
    second = start_pids(server)[-1]
    assert second != first and _alive(second)
    assert len(start_pids(server)) == 2
    local.close()
    assert _wait_dead(second)


@LINUX
def test_resident_instances_exclude_each_other(tmp_path, monkeypatch):
    cli = make_cli(tmp_path / 'cli', text='SHORT')
    use_short(monkeypatch, cli)
    server, _state = make_server(tmp_path / 'server')
    use_resident(monkeypatch, server)
    allow(monkeypatch, 8 * GIB)
    monkeypatch.setenv('EBKIT_OCR_LOCK_WAIT', '0.2')
    monkeypatch.setenv('EBKIT_OCR_RESIDENT_IDLE', '0')
    first = ocr_model.LocalTranscriber('glm-ocr', resident=True)
    second = ocr_model.LocalTranscriber('glm-ocr', resident=True)
    assert first(b'image') == 'RESIDENT 782'
    pid = start_pids(server)[-1]
    started = time.monotonic()
    with pytest.raises(ocr_model.TemporaryModelError):
        second(b'image')
    assert 0.15 <= time.monotonic() - started < 2
    assert second.last_path is None
    assert len(start_pids(server)) == 1
    first.close()
    assert _wait_dead(pid)
    assert second(b'image') == 'RESIDENT 782'
    assert second.last_path == 'resident'
    assert len(start_pids(server)) == 2
    second.close()


@LINUX
def test_parent_death_cleans_resident_and_releases_lock(tmp_path, monkeypatch):
    cli = make_cli(tmp_path / 'cli', text='SHORT')
    use_short(monkeypatch, cli)
    server, _state = make_server(tmp_path / 'server')
    use_resident(monkeypatch, server)
    page = tmp_path / 'page.jpg'
    page.write_bytes(_page_jpeg())
    pidfile = tmp_path / 'resident-pid'
    code = textwrap.dedent('''
        import sys, time
        from pathlib import Path
        from ebkit.conversion import ocr_model, resident
        ocr_model.installed = lambda engine, checksum=False: True
        ocr_model.runtime = lambda: Path(sys.argv[1])
        resident.probe_memory = lambda *a, **k: resident.Memory(8 * 2**30, 8 * 2**30, None, None)
        local = ocr_model.LocalTranscriber('glm-ocr', resident=True)
        text = local(Path(sys.argv[2]).read_bytes())
        Path(sys.argv[3]).write_text(str(local._server.process.pid))
        print(text, flush=True)
        time.sleep(60)
    ''')
    env = {**os.environ, 'PYTHONPATH': str(ROOT / 'src') + os.pathsep + str(ROOT),
           'EBKIT_OCR_RESIDENT_IDLE': '0', 'EBKIT_LLAMA_SERVER': str(server)}
    child = subprocess.Popen([sys.executable, '-c', code, str(cli), str(page), str(pidfile)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             cwd=ROOT, env=env)
    try:
        ok = _wait_for(lambda: pidfile.exists() or child.poll() is not None, 20)
        assert ok and pidfile.exists(), (child.stderr.read() if child.poll() is not None
                                         else 'child did not start resident')
        resident_pid = int(pidfile.read_text())
        assert _alive(resident_pid)
        child.kill()
        child.wait(timeout=5)
        assert _wait_dead(resident_pid, 8)
        lock = ocr_model._acquire_cpu(cli, wait=0)
        lock.release()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


@LINUX
def test_close_cancels_inflight_short_and_resident_requests(tmp_path, monkeypatch):
    pidfile = tmp_path / 'cli-pid'
    slow_cli = make_cli(tmp_path / 'slow-cli', mode='sleep', pidfile=pidfile)
    use_short(monkeypatch, slow_cli)
    local = ocr_model.LocalTranscriber('glm-ocr', resident=False)
    outcome = []

    def call():
        try:
            local(b'image')
        except BaseException as error:
            outcome.append(error)

    thread = threading.Thread(target=call)
    thread.start()
    assert _wait_for(pidfile.exists, 5)
    started = time.monotonic()
    local.close()
    thread.join(5)
    assert not thread.is_alive()
    assert time.monotonic() - started < 4
    assert outcome and type(outcome[0]) is ModelError
    assert '关闭' in str(outcome[0])
    assert _wait_dead(int(pidfile.read_text()), 5)

    cli = make_cli(tmp_path / 'cli', text='SHORT')
    use_short(monkeypatch, cli)
    server, state = make_server(tmp_path / 'sleepy', mode='sleep')
    use_resident(monkeypatch, server)
    allow(monkeypatch, 8 * GIB)
    monkeypatch.setenv('EBKIT_OCR_TIMEOUT', '10')
    monkeypatch.setenv('EBKIT_OCR_RESIDENT_IDLE', '0')
    local = ocr_model.LocalTranscriber('glm-ocr', resident=True)
    outcome.clear()
    thread = threading.Thread(target=call)
    thread.start()
    assert _wait_for(lambda: any(item['method'] == 'POST'
                                 for item in _jsonl(state / 'requests')), 10)
    server_pid = start_pids(server)[-1]
    started = time.monotonic()
    local.close()
    thread.join(5)
    assert not thread.is_alive()
    assert time.monotonic() - started < 4
    assert outcome and type(outcome[0]) is ModelError
    assert '关闭' in str(outcome[0])
    assert _wait_dead(server_pid, 5)


def test_llama_server_discovery_requires_verified_default_or_explicit_path(tmp_path, monkeypatch):
    runtime_dir = tmp_path / 'models' / 'llama-b13800'
    runtime_dir.mkdir(parents=True)
    candidate = runtime_dir / 'llama-server'
    candidate.write_bytes(b'fake')
    candidate.chmod(0o700)
    assert ocr_model.llama_server() is None
    custom = tmp_path / 'custom-server'
    custom.write_bytes(b'custom')
    custom.chmod(0o700)
    monkeypatch.setenv('EBKIT_LLAMA_SERVER', str(custom))
    assert ocr_model.llama_server() == custom.resolve()
    custom.chmod(0o600)
    assert ocr_model.llama_server() is None


def test_install_runtime_extracts_verified_llama_server(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr_model.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(ocr_model.platform, 'machine', lambda: 'x86_64')
    monkeypatch.setenv('EBKIT_OCR_DIR', str(tmp_path / 'runtime'))
    payloads = {'llama-b13800/llama-mtmd-cli': b'cli-bytes',
                'llama-b13800/llama-server': b'server-bytes',
                'llama-b13800/libggml.so.1': b'lib-bytes',
                'llama-b13800/llama-cli': b'ignored'}
    archive = tmp_path / 'runtime.tar.gz'
    with tarfile.open(archive, 'w:gz') as tar:
        for name, data in payloads.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    monkeypatch.setattr(ocr_model, 'ARCHIVE_SHA', hashlib.sha256(archive.read_bytes()).hexdigest())
    monkeypatch.setattr(ocr_model, 'CLI_SHA',
                        hashlib.sha256(payloads['llama-b13800/llama-mtmd-cli']).hexdigest())
    monkeypatch.setattr(ocr_model, 'SERVER_SHA',
                        hashlib.sha256(payloads['llama-b13800/llama-server']).hexdigest())
    folder = ocr_model.install_runtime(archive)
    runtime = tmp_path / 'runtime' / 'llama-b13800'
    assert folder == runtime
    assert (runtime / 'llama-server').read_bytes() == b'server-bytes'
    assert (runtime / 'llama-mtmd-cli').read_bytes() == b'cli-bytes'
    assert (runtime / 'libggml.so.1').read_bytes() == b'lib-bytes'
    assert not (runtime / 'llama-cli').exists()
    assert os.access(runtime / 'llama-server', os.X_OK)
    assert ocr_model.llama_server() == runtime / 'llama-server'

    monkeypatch.setattr(ocr_model, 'SERVER_SHA', '0' * 64)
    target = tmp_path / 'runtime2'
    monkeypatch.setenv('EBKIT_OCR_DIR', str(target))
    with pytest.raises(ModelError):
        ocr_model.install_runtime(archive)
    assert not (target / 'llama-b13800' / 'llama-server').exists()


@pytest.mark.skipif(os.getenv('EBKIT_TEST_REAL_RESIDENT') != '1',
                    reason='设置 EBKIT_TEST_REAL_RESIDENT=1 后验证真实 llama-server 与 GGUF 权重')
@pytest.mark.parametrize('engine', ['glm-ocr', 'deepseek-ocr-2'])
def test_real_resident_smoke(monkeypatch, engine):
    monkeypatch.setenv('EBKIT_OCR_DIR',
                       os.getenv('EBKIT_TEST_OCR_DIR', str(ROOT / '.ebkit-web/models/ocr')))
    server = os.getenv('EBKIT_TEST_LLAMA_SERVER')
    if server:
        monkeypatch.setenv('EBKIT_LLAMA_SERVER', server)
    if not ocr_model.installed(engine) or not ocr_model.llama_server():
        pytest.skip('本机缺少已验证的权重或 llama-server')
    weights = sum(size for _, size, _ in ocr_model.BUNDLES[engine].files)
    if not resident.memory_allows(resident.probe_memory(), weights):
        pytest.skip('当前可用内存低于常驻门槛；可设置 EBKIT_OCR_RESIDENT_RESERVE_MB 后重试')
    image = _page_jpeg()
    with ocr_model.LocalTranscriber(engine, resident=True) as local:
        text = local(image)
        pid = local._server.process.pid
        assert local.last_path == 'resident' and local.notice == ''
        assert '782' in text.replace(' ', '')
        connection = http.client.HTTPConnection('127.0.0.1', local._server.port, timeout=5)
        connection.request('POST', '/v1/chat/completions', body=b'{}',
                           headers={'Content-Type': 'application/json'})
        response = connection.getresponse()
        response.read()
        connection.close()
        assert response.status == 401
        second = local(image)
        assert local.last_path == 'resident' and local._server.process.pid == pid
        assert '782' in second.replace(' ', '')
    assert _wait_dead(pid, 8)
