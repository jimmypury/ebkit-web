"""批量下载：下载计划、ZIP 内容、并发删除保护、清理与错误边界。"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import threading
import time
import zipfile
from contextlib import contextmanager
from urllib.parse import unquote

import pytest

pytest.importorskip('fastapi')
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ebkit.web import job_archives
from ebkit.web.job_archives import mount_archives
from ebkit.web.job_state import save_job
from ebkit.web.jobs import Jobs
from ebkit.web.server import FILES

A = 'a' * 32
B = 'b' * 32
C = 'c' * 32
D = 'd' * 32


async def read_json(request):
    try:
        return await request.json()
    except (ValueError, UnicodeError):
        raise HTTPException(400, '请求需要有效的 JSON') from None


def chinese(text):
    return any('\u4e00' <= char <= '\u9fff' for char in text)


def add_job(home, ident, name='测试书.pdf', *, status='done',
            kinds=('pdf', 'epub', 'report', 'formulas')):
    folder = home / 'jobs' / ident
    folder.mkdir(parents=True)
    (folder / 'input.pdf').write_bytes(b'%PDF-1.4 original input')
    (folder / 'proof').mkdir()
    (folder / 'proof' / 'draft.json').write_text('{"draft": true}', encoding='utf-8')
    contents = {'pdf': b'%PDF-1.4 book ' + ident.encode(),
                'epub': b'PK\x03\x04 epub ' + ident.encode(),
                'report': json.dumps({'id': ident}).encode(),
                'formulas': b'PK\x03\x04 formulas ' + ident.encode()}
    if status == 'done':
        output = folder / 'output'
        output.mkdir()
        (output / 'input.pdf').write_bytes(b'%PDF-1.4 copy of input')
        (output / 'draft.json').write_text('{"draft": true}', encoding='utf-8')
        (output / 'secret.txt').write_bytes(b'private')
        for kind in kinds:
            (output / FILES[kind][0]).write_bytes(contents[kind])
    done = status == 'done'
    save_job(folder, {
        'id': ident, 'name': name, 'status': status,
        'stage': '转换完成' if done else '处理失败',
        'created_at': '2026-01-01T00:00:00+00:00', 'progress': 100 if done else 0,
        'report': {'pages': 1, 'ocr_pages': 0, 'bookmarks': 0, 'warnings': [],
                   'vision_calls': 0, 'decision_calls': 0, 'outline_source': '已有书签',
                   'text_pages': 1} if done else None,
        'error': None if done else '转换未通过验证',
    })
    return folder, contents


@contextmanager
def serve(home, **options):
    jobs = Jobs(home / 'jobs')
    app = FastAPI()
    busy = mount_archives(app, jobs, FILES, read_json, **options)

    @app.delete('/api/jobs/{ident}')
    def remove(ident: str):
        with jobs.lock:
            if busy(ident):
                raise HTTPException(409, '该任务正在打包下载，请稍后再删除')
            jobs.delete(ident)
        return {'ok': True}

    try:
        with TestClient(app) as client:
            yield client, jobs, busy
    finally:
        jobs.close()


def test_all_archive_contains_only_finished_outputs(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True)
    _, first = add_job(home, A, name='同名书.pdf')
    _, second = add_job(home, B, name='同名书.pdf', kinds=('pdf', 'epub', 'report'))
    created = []
    original_mkstemp = job_archives.tempfile.mkstemp

    def record(*args, **kwargs):
        fd, path = original_mkstemp(*args, **kwargs)
        created.append(path)
        return fd, path

    monkeypatch.setattr(job_archives.tempfile, 'mkstemp', record)
    with serve(home) as (client, jobs, busy):
        response = client.post('/api/archives', json={'ids': [A, B], 'kind': 'all'})
        assert response.status_code == 200
        data = response.json()
        assert data['count'] == 2
        assert re.fullmatch(r'/api/archives/[A-Za-z0-9_-]{20,}', data['url'])
        assert created == []  # POST 只登记计划，不创建文件
        assert str(home) not in response.text
        response = client.get(data['url'])
        assert response.status_code == 200
        assert response.headers['content-type'].startswith('application/zip')
        disposition = response.headers['content-disposition']
        assert disposition.startswith('attachment;')
        assert "filename*=utf-8''" in disposition.lower()
        assert '电子书成品' in unquote(disposition)
        assert len(created) == 1
        assert not os.path.exists(created[0])
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert archive.namelist() == [
                '001-同名书/book.pdf', '001-同名书/book.epub', '001-同名书/report.json',
                '001-同名书/formulas.zip',
                '002-同名书/book.pdf', '002-同名书/book.epub', '002-同名书/report.json',
            ]
            assert archive.read('001-同名书/book.pdf') == first['pdf']
            assert archive.read('001-同名书/book.epub') == first['epub']
            assert archive.read('001-同名书/report.json') == first['report']
            assert archive.read('001-同名书/formulas.zip') == first['formulas']
            assert archive.read('002-同名书/book.pdf') == second['pdf']
            assert archive.read('002-同名书/book.epub') == second['epub']
            assert archive.read('002-同名书/report.json') == second['report']
            names = archive.namelist()
            assert all('input' not in name and 'draft' not in name and 'secret' not in name
                       for name in names)
            assert all(info.flag_bits & 0x800 for info in archive.infolist()
                       if not info.filename.isascii())
            # 已压缩的成品直接存储，避免打包大书时重复压缩。
            assert archive.getinfo('001-同名书/book.pdf').compress_type == zipfile.ZIP_STORED
            assert archive.getinfo('001-同名书/book.epub').compress_type == zipfile.ZIP_STORED
            assert archive.getinfo('001-同名书/formulas.zip').compress_type == zipfile.ZIP_STORED
        assert not busy(A) and not busy(B)
        # 同一计划在有效期内可重试，仍会清理临时文件
        response = client.get(data['url'])
        assert response.status_code == 200
        assert len(created) == 2 and not os.path.exists(created[1])


@pytest.mark.parametrize(('kind', 'suffix'), [
    ('pdf', '.pdf'), ('epub', '.epub'), ('report', '.json'), ('formulas', '.zip'),
])
def test_single_kind_archives(tmp_path, kind, suffix):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True)
    _, contents = add_job(home, A, name='中文书.pdf')
    with serve(home) as (client, jobs, busy):
        response = client.post('/api/archives', json={'ids': [A], 'kind': kind})
        assert response.status_code == 200
        assert response.json()['count'] == 1
        response = client.get(response.json()['url'])
        assert response.status_code == 200
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert archive.namelist() == [f'001-中文书{suffix}']
            assert archive.read(archive.namelist()[0]) == contents[kind]


@pytest.mark.parametrize('body', [
    None, [], {}, {'ids': [], 'kind': 'all'}, {'ids': A, 'kind': 'pdf'},
    {'ids': [A], 'kind': 'zip'}, {'ids': [A], 'kind': 'PDF'}, {'ids': [A], 'kind': None},
    {'ids': [A.upper()], 'kind': 'pdf'}, {'ids': ['a' * 31], 'kind': 'pdf'},
    {'ids': ['g' * 32], 'kind': 'pdf'}, {'ids': [123], 'kind': 'pdf'},
])
def test_invalid_requests_return_chinese_4xx(tmp_path, body):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True)
    with serve(home) as (client, jobs, busy):
        response = client.post('/api/archives', json=body)
        assert 400 <= response.status_code < 500
        assert chinese(response.json()['detail'])
        assert str(home) not in response.text


def test_malformed_json_is_rejected(tmp_path):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True)
    with serve(home) as (client, jobs, busy):
        response = client.post('/api/archives', content=b'{',
                               headers={'content-type': 'application/json'})
        assert response.status_code == 400
        assert chinese(response.json()['detail'])


def test_missing_tasks_and_files_are_rejected(tmp_path):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True)
    add_job(home, A, name='完整.pdf')
    add_job(home, B, name='未完成.pdf', status='failed')
    add_job(home, C, name='缺文件.pdf', kinds=('pdf',))
    with serve(home) as (client, jobs, busy):
        response = client.post('/api/archives', json={'ids': ['f' * 32], 'kind': 'pdf'})
        assert response.status_code == 404 and chinese(response.json()['detail'])
        response = client.post('/api/archives', json={'ids': [A, B], 'kind': 'pdf'})
        assert response.status_code == 409 and chinese(response.json()['detail'])
        assert client.post('/api/archives', json={'ids': [C], 'kind': 'pdf'}).status_code == 200
        for kind in ('epub', 'report', 'formulas'):
            response = client.post('/api/archives', json={'ids': [C], 'kind': kind})
            assert response.status_code == 404 and chinese(response.json()['detail'])
        response = client.post('/api/archives', json={'ids': [C], 'kind': 'all'})
        assert response.status_code == 404 and chinese(response.json()['detail'])
        assert str(home) not in response.text


def test_links_and_symlink_loops_are_rejected(tmp_path):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True)
    outside = tmp_path / 'outside.pdf'
    outside.write_bytes(b'%PDF-1.4 outside')
    folder, _ = add_job(home, A, name='链接.pdf')
    target = folder / 'output' / 'book.pdf'
    target.unlink()
    target.symlink_to(outside)
    with serve(home) as (client, jobs, busy):
        for kind in ('pdf', 'all'):
            response = client.post('/api/archives', json={'ids': [A], 'kind': kind})
            assert 400 <= response.status_code < 500
            assert chinese(response.json()['detail'])
            assert str(home) not in response.text and str(outside) not in response.text
    # formulas 是 all 的可选成员，但链接同样拒绝
    folder, _ = add_job(home, B, name='公式链接.pdf')
    formulas = folder / 'output' / 'formulas.zip'
    formulas.unlink()
    formulas.symlink_to(outside)
    with serve(home) as (client, jobs, busy):
        response = client.post('/api/archives', json={'ids': [B], 'kind': 'all'})
        assert 400 <= response.status_code < 500
        assert chinese(response.json()['detail'])
    # output 目录整体换成链接也拒绝
    folder, _ = add_job(home, C, name='目录链接.pdf')
    real = folder / 'real-output'
    (folder / 'output').rename(real)
    (folder / 'output').symlink_to(real, target_is_directory=True)
    with serve(home) as (client, jobs, busy):
        response = client.post('/api/archives', json={'ids': [C], 'kind': 'pdf'})
        assert 400 <= response.status_code < 500
        assert chinese(response.json()['detail'])
    # 自引用链接会让 Path.resolve 抛 RuntimeError，必须按缺失处理而不是 500
    folder, _ = add_job(home, D, name='循环链接.pdf')
    shutil.rmtree(folder / 'output')
    (folder / 'output').symlink_to('output', target_is_directory=True)
    with serve(home) as (client, jobs, busy):
        response = client.post('/api/archives', json={'ids': [D], 'kind': 'pdf'})
        assert 400 <= response.status_code < 500
        assert chinese(response.json()['detail'])


def test_plans_are_bounded_and_expire(tmp_path):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True)
    add_job(home, A, name='书.pdf')
    add_job(home, B, name='另一书.pdf')
    with serve(home, ttl=60, max_plans=2) as (client, jobs, busy):
        urls = [client.post('/api/archives', json={'ids': [A], 'kind': 'pdf'}).json()['url']
                for _ in range(3)]
        assert client.get(urls[0]).status_code == 404
        assert client.get(urls[1]).status_code == 200
        assert client.get(urls[2]).status_code == 200
        assert client.get('/api/archives/unknown-token').status_code == 404
    with serve(home, ttl=0.05) as (client, jobs, busy):
        url = client.post('/api/archives', json={'ids': [A], 'kind': 'pdf'}).json()['url']
        time.sleep(0.1)
        response = client.get(url)
        assert response.status_code == 404 and chinese(response.json()['detail'])
    with serve(home, max_tasks=1) as (client, jobs, busy):
        response = client.post('/api/archives', json={'ids': [A, B], 'kind': 'pdf'})
        assert response.status_code == 400 and chinese(response.json()['detail'])
        response = client.post('/api/archives', json={'ids': [A, A], 'kind': 'pdf'})
        assert response.status_code == 200 and response.json()['count'] == 1


def test_failed_build_removes_temp_and_releases_tasks(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True)
    add_job(home, A, name='书.pdf')
    created = []
    original_mkstemp = job_archives.tempfile.mkstemp

    def record(*args, **kwargs):
        fd, path = original_mkstemp(*args, **kwargs)
        created.append(path)
        return fd, path

    monkeypatch.setattr(job_archives.tempfile, 'mkstemp', record)
    original_copy = job_archives.shutil.copyfileobj

    def fail(*args, **kwargs):
        raise OSError('disk full')

    monkeypatch.setattr(job_archives.shutil, 'copyfileobj', fail)
    with serve(home) as (client, jobs, busy):
        url = client.post('/api/archives', json={'ids': [A], 'kind': 'pdf'}).json()['url']
        response = client.get(url)
        assert response.status_code == 507
        assert chinese(response.json()['detail'])
        assert str(home) not in response.text
        assert len(created) == 1 and not os.path.exists(created[0])
        assert not busy(A)
        monkeypatch.setattr(job_archives.shutil, 'copyfileobj', original_copy)
        response = client.get(url)
        assert response.status_code == 200
        assert len(created) == 2 and not os.path.exists(created[1])


def test_append_sets_known_size_and_stores_pdf(tmp_path, monkeypatch):
    source = tmp_path / 'big.pdf'
    source.write_bytes(b'%PDF-1.4 ' + b'x' * 1000)
    target = tmp_path / 'archive.zip'
    opened = []
    original_open = zipfile.ZipFile.open

    def capture(self, name, mode='r', *args, **kwargs):
        if mode == 'w':
            opened.append((name.file_size, name.compress_type))
        return original_open(self, name, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, 'open', capture)
    job_archives._write_archive(target, [(source, 'big.pdf')])
    assert opened == [(source.stat().st_size, zipfile.ZIP_STORED)]
    with zipfile.ZipFile(target) as archive:
        assert archive.read('big.pdf') == source.read_bytes()


def test_delete_is_blocked_while_packaging(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True)
    add_job(home, A, name='书.pdf')
    started, release = threading.Event(), threading.Event()
    original_copy = job_archives.shutil.copyfileobj

    def slow(source, sink, length=0):
        started.set()
        if not release.wait(5):
            raise AssertionError('build was not released')
        return original_copy(source, sink, length)

    monkeypatch.setattr(job_archives.shutil, 'copyfileobj', slow)
    with serve(home) as (client, jobs, busy):
        url = client.post('/api/archives', json={'ids': [A], 'kind': 'pdf'}).json()['url']
        result = {}

        def run():
            try:
                result['response'] = client.get(url)
            except Exception as exc:  # pragma: no cover - 失败时给出原因
                result['error'] = exc

        thread = threading.Thread(target=run)
        thread.start()
        try:
            assert started.wait(5)
            with jobs.lock:
                assert busy(A)
            response = client.delete(f'/api/jobs/{A}')
            assert response.status_code == 409
            assert (home / 'jobs' / A / 'output' / 'book.pdf').is_file()
        finally:
            release.set()
            thread.join(5)
        assert not thread.is_alive()
        assert 'error' not in result
        assert result['response'].status_code == 200
        assert not busy(A)
        assert client.delete(f'/api/jobs/{A}').status_code == 200
        assert not (home / 'jobs' / A).exists()


def test_concurrent_downloads_clean_up_temporaries(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True)
    add_job(home, A, name='书.pdf')
    created = []
    original_mkstemp = job_archives.tempfile.mkstemp

    def record(*args, **kwargs):
        fd, path = original_mkstemp(*args, **kwargs)
        created.append(path)
        return fd, path

    monkeypatch.setattr(job_archives.tempfile, 'mkstemp', record)
    barrier = threading.Barrier(2, timeout=5)
    original_copy = job_archives.shutil.copyfileobj

    def synchronized(source, sink, length=0):
        barrier.wait()
        return original_copy(source, sink, length)

    monkeypatch.setattr(job_archives.shutil, 'copyfileobj', synchronized)
    with serve(home) as (client, jobs, busy):
        url = client.post('/api/archives', json={'ids': [A], 'kind': 'pdf'}).json()['url']
        with TestClient(client.app) as other:
            results = {}

            def run(name, target):
                try:
                    results[name] = target.get(url)
                except Exception as exc:  # pragma: no cover - 失败时给出原因
                    results[name] = exc

            threads = [threading.Thread(target=run, args=('first', client)),
                       threading.Thread(target=run, args=('second', other))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            assert all(not thread.is_alive() for thread in threads)
        assert results['first'].status_code == 200
        assert results['second'].status_code == 200
        assert len(created) == 2
        assert not any(os.path.exists(path) for path in created)
        assert not busy(A)


def test_download_revalidates_plan_and_cleans_invalid_plans(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True)
    add_job(home, A, name='书.pdf')
    created = []
    original_mkstemp = job_archives.tempfile.mkstemp

    def record(*args, **kwargs):
        fd, path = original_mkstemp(*args, **kwargs)
        created.append(path)
        return fd, path

    monkeypatch.setattr(job_archives.tempfile, 'mkstemp', record)
    with serve(home) as (client, jobs, busy):
        url = client.post('/api/archives', json={'ids': [A], 'kind': 'pdf'}).json()['url']
        jobs.delete(A)
        response = client.get(url)
        assert response.status_code == 404 and chinese(response.json()['detail'])
        assert created == []
        response = client.get(url)
        assert response.status_code == 404 and chinese(response.json()['detail'])
        assert created == []


def _scope(spec_version):
    return {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': spec_version},
            'http_version': '1.1', 'method': 'GET', 'scheme': 'http',
            'path': '/api/archives/token', 'raw_path': b'/api/archives/token',
            'query_string': b'', 'root_path': '', 'headers': [],
            'client': ('test', 1), 'server': ('test', 80)}


def _temporary_archive(tmp_path):
    path = tmp_path / 'archive.zip'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('a.txt', 'x' * 100000)
    return path


def test_response_cleans_up_when_client_disconnects(tmp_path):
    path = _temporary_archive(tmp_path)
    response = job_archives._ArchiveResponse(path, media_type='application/zip', filename='下载.zip')
    sent = []

    async def scenario():
        async def receive():
            return {'type': 'http.disconnect'}

        async def send(message):
            sent.append(message)

        await response(_scope('2.0'), receive, send)

    asyncio.run(scenario())
    assert not path.exists()
    assert any(message['type'] == 'http.response.start' for message in sent)


def test_response_cleans_up_when_send_fails(tmp_path):
    path = _temporary_archive(tmp_path)
    response = job_archives._ArchiveResponse(path, media_type='application/zip', filename='下载.zip')

    async def scenario():
        async def receive():
            return {'type': 'http.disconnect'}

        async def send(message):
            if message['type'] == 'http.response.body':
                raise OSError('client gone')

        with pytest.raises(OSError):
            await response(_scope('2.4'), receive, send)

    asyncio.run(scenario())
    assert not path.exists()


def test_archive_entry_names_are_safe_and_unique(tmp_path):
    home = tmp_path / 'home'
    (home / 'jobs').mkdir(parents=True)
    add_job(home, A, name='  同名:书*? .pdf', kinds=('pdf', 'epub', 'report'))
    add_job(home, B, name='  同名:书*? .pdf', kinds=('pdf', 'epub', 'report'))
    add_job(home, C, name='... .pdf', kinds=('pdf', 'epub', 'report'))
    with serve(home) as (client, jobs, busy):
        response = client.post('/api/archives', json={'ids': [A, B, C], 'kind': 'all'})
        assert response.status_code == 200
        response = client.get(response.json()['url'])
        assert response.status_code == 200
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = archive.namelist()
            assert names[0] == '001-同名_书__/book.pdf'
            assert names[3] == '002-同名_书__/book.pdf'
            assert names[6] == '003-未命名/book.pdf'
            assert len(set(names)) == len(names)
            for name in names:
                assert not any(char in name for char in '<>:"|?*\\')
                assert all(part not in ('', '.', '..') for part in name.split('/'))
                assert all(ord(char) >= 32 for char in name)
