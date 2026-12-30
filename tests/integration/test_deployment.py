"""CI 与容器部署回归。

静态部分不依赖 Docker：校验构建上下文白名单、镜像非 root/健康检查、Compose 回环发布与持久卷、
容器入口保留 Host 与同源校验、CI 工作流限制，以及普通 ebkit-web 的默认监听行为。
设置 ``EBKIT_TEST_IMAGE`` 后，还会在隔离的 Compose 项目名和随机回环端口上验证镜像构建内容、
健康检查、同源访问、合成 PDF 转换、启动不自动下载模型、手动/离线初始化、持久卷重启和平稳停止。
测试只使用合成数据和临时目录，只清理自己创建的 ``ebkit-test-*`` 项目，不执行全局清理。
"""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

PRIVATE_ENV_KEYS = (
    'API_KEY', 'API_URL', 'VISION_MODEL', 'DECISION_MODEL',
    'EBKIT_LAYOUT_DIR', 'EBKIT_FORMULA_DIR', 'EBKIT_OCR_DIR', 'EBKIT_MTMD_CLI',
    'EBKIT_DATA_DIR', 'EBKIT_ENV_FILE', 'EBKIT_HOST', 'EBKIT_PORT',
    'EBKIT_IMAGE', 'EBKIT_PUBLIC_PYPI', 'EBKIT_PUBLIC_DEBIAN',
    'COMPOSE_FILE', 'COMPOSE_PROJECT_NAME', 'COMPOSE_PROFILES', 'COMPOSE_ENV_FILES',
)


def _clean_env(**overrides) -> dict:
    """隔离宿主私有配置；保留 PATH、DOCKER_CONFIG 等运行测试必需的环境。"""
    env = {key: value for key, value in os.environ.items() if key not in PRIVATE_ENV_KEYS}
    env.pop('PYTHONPATH', None)
    env.update({key: str(value) for key, value in overrides.items()})
    return env


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _http(port, method, path, *, headers=None, body=None, timeout=10):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        return response.status, {key.lower(): value for key, value in response.getheaders()}, data
    finally:
        connection.close()


def _wait_ready(port, timeout=60):
    deadline = time.monotonic() + timeout
    last = '尚未响应'
    while time.monotonic() < deadline:
        try:
            status, _, body = _http(port, 'GET', '/api/settings', timeout=2)
            if status == 200:
                return json.loads(body)
            last = f'HTTP {status}'
        except (OSError, http.client.HTTPException) as error:
            last = type(error).__name__
        time.sleep(0.2)
    raise AssertionError(f'服务未在 {timeout} 秒内就绪（{last}）')


def _ready_or_fail(process, port):
    try:
        return _wait_ready(port, timeout=30)
    except AssertionError:
        if process.poll() is not None:
            _, error = process.communicate(timeout=2)
            pytest.fail(f'入口提前退出（{process.returncode}）：{error[-600:]}')
        raise


# ------------------------------------------------------------------ 静态契约


def test_dockerignore_is_whitelist_only():
    lines = [
        line.strip()
        for line in (ROOT / '.dockerignore').read_text('utf-8').splitlines()
        if line.strip() and not line.lstrip().startswith('#')
    ]
    assert lines[0] == '*'
    allowed = {
        'pyproject.toml', 'README.md', 'init.py',
        'src', 'src/**', 'docker', 'docker/**',
    }
    includes = {line[1:] for line in lines if line.startswith('!')}
    assert includes == allowed
    exclusions = [line for line in lines[1:] if not line.startswith('!')]
    assert exclusions == ['**/__pycache__', '**/*.pyc', '**/*.egg-info']
    for forbidden in ('.env', 'config', '.ebkit-web', 'pdfs', 'ebook-output', 'tests', 'docs', '.git', '.venv'):
        assert forbidden not in includes


def test_dockerfile_contract():
    text = (ROOT / 'Dockerfile').read_text('utf-8')
    lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith('#')
    ]
    assert lines[0] == 'FROM python:3.12-slim-bookworm'
    assert 'USER ebkit' in lines and 'USER root' not in lines
    assert 'EXPOSE 8765' in lines
    assert 'VOLUME ["/data"]' in lines
    assert 'ENTRYPOINT ["python", "/app/docker/entrypoint.py"]' in lines
    assert 'CMD ["serve"]' in lines
    assert any(line.startswith('HEALTHCHECK') for line in lines)
    assert 'HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \\' in text
    assert 'libgl1' in text and 'libglib2.0-0' in text
    assert 'EBKIT_PUBLIC_PYPI' in text and 'EBKIT_PUBLIC_DEBIAN' in text
    assert 'PIP_INDEX_URL' not in text
    assert "'.[web]'" in text and '.[web,dev' not in text
    assert 'rm -rf /app/src /app/build' in text
    assert 'chmod -R a+rX /app' in text
    assert 'PYTHONSAFEPATH=1' in text
    assert 'COPY src ./src' in lines
    assert not any(line.startswith('COPY . ') for line in lines)


def test_compose_defaults_are_loopback_and_persistent(tmp_path):
    yaml = pytest.importorskip('yaml')
    data = yaml.safe_load((ROOT / 'compose.yaml').read_text('utf-8'))
    assert data['name'] == 'ebkit'
    service = data['services']['web']
    assert service['ports'] == ['127.0.0.1:${EBKIT_PORT:-8765}:8765']
    assert service['volumes'] == ['data:/data']
    assert 'data' in data['volumes']
    assert service['cap_drop'] == ['ALL']
    assert 'no-new-privileges:true' in service['security_opt']
    assert service['stop_grace_period'] == '30s'
    assert service['init'] is True
    assert service['healthcheck']['test'] == ['CMD', 'python', '/app/docker/healthcheck.py']
    assert not service.get('privileged')
    # 不覆盖入口/命令，启动时不会执行 init.py 或自动下载模型。
    assert 'command' not in service and 'entrypoint' not in service
    environment = service['environment']
    assert environment['EBKIT_HOST'] == '0.0.0.0'
    assert str(environment['EBKIT_PORT']) == '8765'
    assert set(service['build']['args']) == {'EBKIT_PUBLIC_PYPI', 'EBKIT_PUBLIC_DEBIAN'}
    assert 'PIP_INDEX_URL' not in str(service['build'])

    docker = shutil.which('docker')
    if docker:
        empty = tmp_path / 'empty.env'
        empty.write_text('', encoding='utf-8')
        result = subprocess.run(
            [docker, 'compose', '--env-file', str(empty), '-f', str(ROOT / 'compose.yaml'),
             '-p', 'ebkit-config-check', 'config', '--quiet'],
            cwd=ROOT, env=_clean_env(), capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stderr[-1000:]


def test_ci_workflow_limits_and_clean_install():
    yaml = pytest.importorskip('yaml')
    text = (ROOT / '.github' / 'workflows' / 'ci.yml').read_text('utf-8')
    data = yaml.safe_load(text)
    triggers = data.get('on', data.get(True))
    assert isinstance(triggers, dict) and {'push', 'pull_request'} <= set(triggers)
    assert data['permissions'] == {'contents': 'read'}
    assert data['concurrency']['cancel-in-progress'] is True
    assert 'github.workflow' in data['concurrency']['group']
    assert 'pull_request_target' not in text
    assert 'upload-artifact' not in text
    assert 'secrets.' not in text
    assert '.venv' not in text

    jobs = data['jobs']
    assert set(jobs) == {'test', 'package', 'container'}
    for job in jobs.values():
        assert job['timeout-minutes'] > 0

    test_job = jobs['test']
    checkout = 'actions/' + 'check' + 'out@v4'
    all_uses = [
        step['uses']
        for job in jobs.values()
        for step in job['steps']
        if 'uses' in step
    ]
    assert all(step in (checkout, 'actions/setup-python@v5') for step in all_uses)
    assert all_uses.count(checkout) == 3
    matrix = test_job['strategy']['matrix']['include']
    assert {entry['python-version'] for entry in matrix} == {'3.10', '3.12'}
    assert any(entry.get('browser') for entry in matrix)
    test_runs = '\n'.join(step.get('run', '') for step in test_job['steps'])
    assert "pip install -e '.[web,dev,config]'" in test_runs
    assert 'playwright install --with-deps chromium' in test_runs
    assert 'test_ocr_browser.py' in test_runs and 'test_proof_regions.py' in test_runs
    assert 'skipped' in test_runs
    assert 'python -m compileall' in test_runs

    package_runs = '\n'.join(step.get('run', '') for step in jobs['package']['steps'])
    assert 'python -m build --wheel --outdir dist' in package_runs
    assert "base_url='http://localhost'" in package_runs
    assert 'ebkit-web' in package_runs and 'entry_points' in package_runs

    container_steps = jobs['container']['steps']
    container_runs = '\n'.join(step.get('run', '') for step in container_steps)
    assert 'docker compose -f compose.yaml config --quiet' in container_runs
    assert 'docker build -t ebkit-web:ci .' in container_runs
    assert any(
        step.get('env', {}).get('EBKIT_TEST_IMAGE') == 'ebkit-web:ci'
        for step in container_steps
    )


# ------------------------------------------------------------------ 本机入口


def test_container_entrypoint_defaults(monkeypatch):
    for key in PRIVATE_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    spec = importlib.util.spec_from_file_location(
        'ebkit_container_entrypoint', ROOT / 'docker' / 'entrypoint.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    options = module.build_parser().parse_args([])
    assert options.host == '0.0.0.0'
    assert options.port == 8765
    assert options.data_dir == Path('/data/.ebkit-web')
    assert options.env_file == Path('/data/.env')
    with pytest.raises(SystemExit):
        module.build_parser().parse_args(['--port', '70000'])


def test_normal_ebkit_web_keeps_loopback_default(tmp_path, monkeypatch):
    import uvicorn

    from ebkit.web import server

    captured = {}

    def fake_run(app, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(uvicorn, 'run', fake_run)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, 'argv', ['ebkit-web'])
    for key in ('API_KEY', 'API_URL', 'VISION_MODEL', 'DECISION_MODEL'):
        monkeypatch.delenv(key, raising=False)
    for key in ('EBKIT_LAYOUT_DIR', 'EBKIT_FORMULA_DIR', 'EBKIT_OCR_DIR'):
        monkeypatch.setenv(key, str(tmp_path / 'models'))
    server.main()
    assert captured['host'] == '127.0.0.1'
    assert captured['port'] == 8765
    assert captured['proxy_headers'] is False
    assert captured['access_log'] is False
    assert (tmp_path / '.ebkit-web' / 'jobs').is_dir()


def test_container_entrypoint_serves_guards_and_persists(tmp_path):
    models = tmp_path / 'models'
    env = _clean_env(
        EBKIT_LAYOUT_DIR=models,
        EBKIT_FORMULA_DIR=models,
        EBKIT_OCR_DIR=models / 'ocr',
        PYTHONSAFEPATH='1',
    )
    data = tmp_path / 'data'
    env_file = tmp_path / 'missing.env'
    entrypoint = str(ROOT / 'docker' / 'entrypoint.py')

    def launch(port):
        return subprocess.Popen(
            [sys.executable, entrypoint, '--host', '127.0.0.1', '--port', str(port),
             '--data-dir', str(data), '--env-file', str(env_file)],
            cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def stop(process):
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
        try:
            code = process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
            pytest.fail('容器入口未在 SIGTERM 后平稳退出')
        # uvicorn 完成 lifespan 收尾后会重新抛出收到的信号，因此正常码为 0 或 -SIGTERM。
        return code

    port = _free_port()
    process = launch(port)
    try:
        settings = _ready_or_fail(process, port)
        assert settings['layout']['engine'] == 'auto'
        revision = settings['revision']
        status, headers, body = _http(port, 'GET', '/')
        assert status == 200 and b'app.js' in body
        assert 'content-security-policy' in headers
        assert _http(port, 'GET', '/static/app.js')[0] == 200
        # Host 白名单与同源写请求校验保留。
        assert _http(port, 'GET', '/api/settings', headers={'Host': 'evil.invalid'})[0] == 400
        assert _http(port, 'GET', '/api/settings', headers={'Host': f'localhost:{port}'})[0] == 200
        payload = json.dumps({'layout': {'engine': 'rules'}}).encode('utf-8')
        origin = f'http://127.0.0.1:{port}'
        headers = {
            'Content-Type': 'application/json',
            'Content-Length': str(len(payload)),
            'X-Ebkit-Settings': revision,
            'Origin': origin,
        }
        assert _http(port, 'PUT', '/api/settings', headers=headers, body=payload)[0] == 403
        status, _, _ = _http(
            port, 'PUT', '/api/settings',
            headers={**headers, 'X-Ebkit': '1', 'Origin': 'http://evil.invalid'}, body=payload)
        assert status == 403
        status, _, body = _http(
            port, 'PUT', '/api/settings',
            headers={**headers, 'X-Ebkit': '1'}, body=payload)
        assert status == 200, body
        assert json.loads(body)['layout']['engine'] == 'rules'
        saved = data / 'settings.json'
        assert saved.is_file() and saved.stat().st_mode & 0o077 == 0
        assert json.loads(saved.read_text('utf-8'))['layout']['engine'] == 'rules'
        assert (data / 'jobs').is_dir()
        assert stop(process) in (0, -signal.SIGTERM)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)

    port = _free_port()
    process = launch(port)
    try:
        restored = _ready_or_fail(process, port)
        assert restored['layout']['engine'] == 'rules'
        assert stop(process) in (0, -signal.SIGTERM)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_container_entrypoint_execs_other_commands(tmp_path):
    env = _clean_env(
        EBKIT_LAYOUT_DIR=tmp_path / 'models',
        EBKIT_FORMULA_DIR=tmp_path / 'models',
        EBKIT_OCR_DIR=tmp_path / 'models' / 'ocr',
        PYTHONSAFEPATH='1',
    )
    entrypoint = str(ROOT / 'docker' / 'entrypoint.py')
    done = subprocess.run(
        [sys.executable, entrypoint, sys.executable, '-c', 'print("passthrough-ok")'],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20,
    )
    assert done.returncode == 0 and done.stdout.strip() == 'passthrough-ok'
    listed = subprocess.run(
        [sys.executable, entrypoint, sys.executable, str(ROOT / 'init.py'), '--list'],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
    )
    assert listed.returncode == 0 and 'RapidOCR' in listed.stdout


# ------------------------------------------------------------------ Docker 冒烟


def _docker(*args, check=True, timeout=180):
    result = subprocess.run(
        ['docker', *args], cwd=ROOT, env=_clean_env(),
        capture_output=True, text=True, timeout=timeout,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f'docker 命令失败（{result.returncode}）：{" ".join(args[:3])}\n'
            f'{result.stdout[-1500:]}\n{result.stderr[-1500:]}'
        )
    return result


def _docker_image():
    image = os.environ.get('EBKIT_TEST_IMAGE', '').strip()
    if not image:
        pytest.skip('未设置 EBKIT_TEST_IMAGE；先构建镜像并指定镜像标签后运行容器冒烟')
    if shutil.which('docker') is None:
        pytest.fail('已设置 EBKIT_TEST_IMAGE 但找不到 docker 命令')
    if _docker('info', check=False, timeout=30).returncode != 0:
        pytest.fail('已设置 EBKIT_TEST_IMAGE 但 Docker 守护程序不可用')
    if _docker('image', 'inspect', image, check=False, timeout=30).returncode != 0:
        pytest.fail(f'本地不存在测试镜像 {image}，请先构建镜像')
    if _docker('compose', 'version', check=False, timeout=30).returncode != 0:
        pytest.fail('已设置 EBKIT_TEST_IMAGE 但 docker compose 不可用')
    return image


def _docker_run_python(image, code, timeout=120):
    result = _docker(
        'run', '--rm', '--network', 'none', '--entrypoint', 'python', image, '-c', code,
        timeout=timeout,
    )
    return result.stdout.strip()


def test_image_layout_is_non_root_and_clean():
    image = _docker_image()
    inspect = json.loads(_docker('image', 'inspect', image).stdout)[0]
    config = inspect['Config']
    assert config['User'] in ('ebkit', '10001', '10001:10001')
    healthcheck = config.get('Healthcheck') or {}
    assert healthcheck.get('Test', [])[:2] == ['CMD', 'python']
    assert any('healthcheck.py' in item for item in healthcheck.get('Test', []))
    assert '8765/tcp' in (config.get('ExposedPorts') or {})
    env = dict(item.split('=', 1) for item in config.get('Env', []) if '=' in item)
    assert env['EBKIT_HOST'] == '0.0.0.0'
    assert env['EBKIT_PORT'] == '8765'
    assert env['EBKIT_DATA_DIR'] == '/data/.ebkit-web'
    assert env['EBKIT_LAYOUT_DIR'] == '/data/.ebkit-web/models'
    assert env['EBKIT_FORMULA_DIR'] == '/data/.ebkit-web/models'
    assert env['EBKIT_OCR_DIR'] == '/data/.ebkit-web/models/ocr'
    assert env['PYTHONSAFEPATH'] == '1'
    assert 'API_KEY' not in env and 'API_URL' not in env

    listing = json.loads(_docker_run_python(
        image, "import json, os; print(json.dumps(sorted(os.listdir('/app'))))"))
    assert set(listing) == {'README.md', 'pyproject.toml', 'init.py', 'docker'}
    docker_dir = json.loads(_docker_run_python(
        image, "import json, os; print(json.dumps(sorted(os.listdir('/app/docker'))))"))
    assert set(docker_dir) == {'entrypoint.py', 'healthcheck.py'}

    data = json.loads(_docker_run_python(
        image,
        "import json, os, pathlib; st=os.stat('/data'); "
        "print(json.dumps({'uid': st.st_uid, 'now': os.getuid(), "
        "'files': sorted(str(p) for p in pathlib.Path('/data').rglob('*'))}))",
    ))
    assert data['uid'] == 10001 and data['now'] == 10001
    assert data['files'] == []

    package = json.loads(_docker_run_python(
        image,
        "import json, pathlib, ebkit, cv2, fitz, rapidocr_onnxruntime; "
        "print(json.dumps({'path': str(pathlib.Path(ebkit.__file__).resolve()), "
        "'cwd': str(pathlib.Path.cwd())}))",
    ))
    # 运行阶段不保留源码树，入口使用 site-packages 中已安装的包，不借用项目 cwd。
    assert 'site-packages' in package['path']
    assert not package['path'].startswith('/app/')
    assert package['cwd'] == '/data'


class _Compose:
    def __init__(self, project, port, image, empty):
        self.project = project
        self.port = port
        self.image = image
        self.empty = empty

    def __call__(self, *args, check=True, timeout=180):
        result = subprocess.run(
            ['docker', 'compose', '--env-file', str(self.empty), '-p', self.project,
             '-f', str(ROOT / 'compose.yaml'), *args],
            cwd=ROOT,
            env=_clean_env(EBKIT_PORT=self.port, EBKIT_IMAGE=self.image),
            capture_output=True, text=True, timeout=timeout,
        )
        if check and result.returncode != 0:
            raise AssertionError(
                f'compose 命令失败（{result.returncode}）：{" ".join(args[:4])}\n'
                f'{result.stdout[-1500:]}\n{result.stderr[-1500:]}'
            )
        return result


@pytest.fixture
def compose_stack(tmp_path):
    image = _docker_image()
    project = 'ebkit-test-' + uuid.uuid4().hex[:10]
    assert project.startswith('ebkit-test-')
    empty = tmp_path / 'empty.env'
    empty.write_text('', encoding='utf-8')
    stack = _Compose(project, _free_port(), image, empty)
    try:
        yield stack
    finally:
        # 只清理本测试随机创建的隔离项目与卷；不触碰其他容器，不执行全局清理。
        assert project.startswith('ebkit-test-')
        containers = _docker(
            'ps', '-aq', '--filter', f'label=com.docker.compose.project={project}',
            check=False, timeout=30,
        ).stdout.split()
        if containers:
            _docker('rm', '-f', *containers, check=False, timeout=60)
        _docker(
            'compose', '--env-file', str(empty), '-p', project,
            '-f', str(ROOT / 'compose.yaml'), 'down', '-v', '--remove-orphans',
            check=False, timeout=120,
        )


def _container_id(stack):
    ids = stack('ps', '-q', 'web').stdout.strip().splitlines()
    assert ids, '未找到 Compose 容器'
    return ids[0]


def _wait_healthy(stack, timeout=60):
    deadline = time.monotonic() + timeout
    last = 'unknown'
    while time.monotonic() < deadline:
        ids = stack('ps', '-q', 'web', check=False).stdout.strip().splitlines()
        if ids:
            result = _docker(
                'inspect', '--format', '{{.State.Health.Status}}', ids[0],
                check=False, timeout=15,
            )
            last = result.stdout.strip() or result.stderr.strip()
            if last == 'healthy':
                return ids[0]
        time.sleep(0.5)
    raise AssertionError(f'容器健康检查未在 {timeout} 秒内通过：{last}')


def _wait_stack_ready(stack):
    try:
        return _wait_ready(stack.port)
    except AssertionError as error:
        logs = stack('logs', '--tail', '40', check=False)
        raise AssertionError(
            f'{error}\n容器日志末尾：\n{logs.stdout[-1500:]}\n{logs.stderr[-500:]}'
        ) from None


def _exec(stack, code):
    return stack('exec', '-T', 'web', 'python', '-c', code).stdout.strip()


def _data_files(stack):
    raw = _exec(
        stack,
        "import json, pathlib; root = pathlib.Path('/data'); "
        "print(json.dumps(sorted(str(p.relative_to(root)) "
        "for p in root.rglob('*') if p.is_file())))",
    )
    return json.loads(raw)


def _synthetic_pdf():
    fitz = pytest.importorskip('fitz')
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 120), 'Container persistence check.', fontsize=16)
        return doc.tobytes()


def test_compose_health_guards_conversion_and_persistence(compose_stack):
    httpx = pytest.importorskip('httpx')
    fitz = pytest.importorskip('fitz')
    stack = compose_stack
    port = stack.port
    base = f'http://127.0.0.1:{port}'
    stack('up', '-d', '--no-build')
    _wait_stack_ready(stack)
    _wait_healthy(stack)

    # 只发布到宿主回环地址；容器以非 root 运行；健康检查未触发模型下载。
    assert stack('port', 'web', '8765').stdout.strip() == f'127.0.0.1:{port}'
    assert _exec(stack, 'import os; print(os.getuid())') == '10001'
    initial_files = _data_files(stack)
    assert not [name for name in initial_files if name.endswith(('.onnx', '.gguf', '.partial'))], initial_files

    # Host 白名单与同源写请求校验保留。
    status, _, body = _http(port, 'GET', '/api/settings', headers={'Host': 'evil.invalid'})
    assert status == 400 and b'Invalid host header' in body
    assert _http(port, 'GET', '/api/settings', headers={'Host': f'localhost:{port}'})[0] == 200
    status, headers, body = _http(port, 'GET', '/')
    assert status == 200 and b'app.js' in body and 'content-security-policy' in headers
    assert _http(port, 'GET', '/static/app.js')[0] == 200

    settings = _wait_ready(port)
    assert settings['layout']['engine'] == 'auto'
    assert settings['local_ocr'] is True
    revision = settings['revision']
    payload = json.dumps({'layout': {'engine': 'rules'}}).encode('utf-8')
    headers = {
        'Content-Type': 'application/json',
        'Content-Length': str(len(payload)),
        'X-Ebkit-Settings': revision,
        'Origin': base,
    }
    assert _http(port, 'PUT', '/api/settings', headers=headers, body=payload)[0] == 403
    status, _, _ = _http(
        port, 'PUT', '/api/settings',
        headers={**headers, 'X-Ebkit': '1', 'Origin': 'http://evil.invalid'}, body=payload)
    assert status == 403
    status, _, body = _http(
        port, 'PUT', '/api/settings', headers={**headers, 'X-Ebkit': '1'}, body=payload)
    assert status == 200, body
    saved = json.loads(body)
    assert saved['layout']['engine'] == 'rules'
    revision = saved['revision']

    # 合成原生 PDF 转换并下载；过程中不使用模型或远程服务。
    source = _synthetic_pdf()
    with httpx.Client(base_url=base, trust_env=False, timeout=30.0,
                      headers={'X-Ebkit': '1'}) as client:
        upload = client.post(
            '/api/jobs',
            files={'file': ('persist.pdf', source, 'application/pdf')},
            headers={'X-Ebkit-Settings': revision, 'X-Ebkit-Upload': 'e' * 32, 'Origin': base},
        )
        assert upload.status_code == 202, upload.text
        ident = upload.json()['id']
        deadline = time.monotonic() + 120
        job = None
        while time.monotonic() < deadline:
            detail = client.get(f'/api/jobs/{ident}')
            assert detail.status_code == 200, detail.text
            job = detail.json()
            if job['status'] not in ('queued', 'running'):
                break
            time.sleep(0.25)
        else:
            pytest.fail('容器转换任务超时')
        assert job['status'] == 'done', job.get('error')
        assert job['report']['text_pages'] == 1
        exported = client.get(f'/api/jobs/{ident}/download/pdf')
        assert exported.status_code == 200 and exported.content.startswith(b'%PDF-')
        with fitz.open(stream=exported.content, filetype='pdf') as document:
            assert 'Container persistence check' in document[0].get_text()
        report = client.get(f'/api/jobs/{ident}/download/report')
        assert report.status_code == 200 and report.json()['pages'] == 1

    files = _data_files(stack)
    assert any(name.endswith(f'jobs/{ident}/output/book.pdf') for name in files), files
    assert any(name.endswith(f'jobs/{ident}/job.json') for name in files), files
    assert any(name.endswith('settings.json') for name in files), files
    assert not [name for name in files if name.endswith(('.onnx', '.gguf', '.partial'))], files
    stack('exec', '-T', 'web', 'python', '-c',
          "from pathlib import Path; path = Path('/data/.ebkit-web/models/persist-marker'); "
          "path.parent.mkdir(parents=True, exist_ok=True); "
          "path.write_text('kept', encoding='utf-8')")

    # 删除容器但保留命名卷后重建：任务、设置、导出和模型目录仍在。
    stack('down')
    stack('up', '-d', '--no-build')
    _wait_stack_ready(stack)
    _wait_healthy(stack)
    after = _data_files(stack)
    assert any(name.endswith('models/persist-marker') for name in after), after
    assert _exec(
        stack,
        "import pathlib; print(pathlib.Path('/data/.ebkit-web/models/persist-marker')"
        ".read_text(encoding='utf-8'))",
    ) == 'kept'
    with httpx.Client(base_url=base, trust_env=False, timeout=30.0) as client:
        restored = client.get('/api/settings')
        assert restored.status_code == 200
        assert restored.json()['layout']['engine'] == 'rules'
        listing = client.get('/api/jobs').json()['jobs']
        assert any(item['id'] == ident and item['status'] == 'done' for item in listing)
        exported_after = client.get(f'/api/jobs/{ident}/download/pdf')
        assert exported_after.status_code == 200 and exported_after.content.startswith(b'%PDF-')
        with fitz.open(stream=exported_after.content, filetype='pdf') as document:
            assert 'Container persistence check' in document[0].get_text()

    # 平稳停止：SIGTERM 触发的正常退出码为 143（uvicorn 收尾后重抛信号）或 0，不能是 137 强杀。
    current = _container_id(stack)
    stack('stop', 'web')
    state = _docker(
        'inspect', '--format', '{{.State.Status}} {{.State.ExitCode}}', current,
    ).stdout.strip()
    assert state in ('exited 0', 'exited 143'), state


def test_compose_manual_model_init_and_offline_source(compose_stack, tmp_path):
    stack = compose_stack
    stack('up', '-d', '--no-build')
    _wait_stack_ready(stack)
    _wait_healthy(stack)

    listed = stack('run', '--rm', '--no-deps', 'web', 'python', '/app/init.py', '--list')
    assert 'RapidOCR' in listed.stdout and 'pp-doclayout-v3' in listed.stdout
    preview = stack(
        'run', '--rm', '--no-deps', 'web', 'python', '/app/init.py',
        '--dry-run', '--recommended',
    )
    output = preview.stdout + preview.stderr
    assert 'pp-doclayout-v3' in output and 'pix2text-mfr-1.5' in output
    assert '/data/.ebkit-web/models' in output
    assert not [name for name in _data_files(stack) if name.endswith(('.onnx', '.gguf', '.partial'))]

    missing = stack(
        'run', '--rm', '--no-deps', 'web', 'python', '/app/init.py',
        '--status', '--recommended', check=False,
    )
    assert missing.returncode == 1
    assert '缺失' in missing.stdout + missing.stderr

    offline = tmp_path / 'offline-models'
    offline.mkdir()
    (offline / 'pp_doc_layoutv3.onnx').write_bytes(b'not a verified model')
    failed = stack(
        'run', '--rm', '--no-deps', '-v', f'{offline}:/offline:ro', 'web',
        'python', '/app/init.py', '--source', '/offline',
        '--models', 'pp-doclayout-v3', '--yes', check=False,
    )
    assert failed.returncode == 1
    message = failed.stdout + failed.stderr
    assert '失败' in message and 'pp-doclayout-v3' in message
    assert not [name for name in _data_files(stack) if name.endswith(('.onnx', '.partial'))]
