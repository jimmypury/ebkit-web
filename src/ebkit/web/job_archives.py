"""批量下载：短期下载计划与磁盘临时 ZIP。

``POST /api/archives`` 只校验任务与成品并登记计划，不创建文件；
``GET /api/archives/{token}`` 重新校验后在任务锁之外把允许的成品写入临时 ZIP，
再由 FileResponse 分块发送，结束、失败或连接断开后删除临时文件。
打包期间通过 ``busy(ident)`` 阻止删除对应任务，重 I/O 不持有 ``jobs.lock``。
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
import zipfile
from collections import OrderedDict
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

KINDS = ('all', 'pdf', 'epub', 'report', 'formulas')
REQUIRED = ('pdf', 'epub', 'report')
PLAN_TTL = 600
MAX_PLANS = 32
MAX_TASKS = 200
_LABELS = {'all': '全部转换成品', 'pdf': 'PDF', 'epub': 'EPUB',
           'report': '识别报告', 'formulas': '公式包'}
_ID = re.compile(r'[a-f0-9]{32}')
_BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_MAX_TITLE = 80
_CHUNK = 1024 * 1024


def _remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _plain_dir(path):
    """真实目录；路径中任何一段是符号链接都不接受。"""
    try:
        return path.resolve() == path and stat.S_ISDIR(path.lstat().st_mode)
    except (OSError, RuntimeError):
        return False


def _artifact(folder, filename):
    """返回 output/ 下固定名称的常规文件；缺失返回 None，链接等异常直接拒绝。"""
    output = folder / 'output'
    path = output / filename
    if path.parent != output or not _plain_dir(folder) or not _plain_dir(output):
        raise HTTPException(404, '所选任务缺少可下载的成品文件')
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise HTTPException(404, '所选任务缺少可下载的成品文件') from None
    if not stat.S_ISREG(info.st_mode):
        raise HTTPException(409, '所选任务的成品文件不可用，请重新转换')
    try:
        if path.resolve() != path:
            raise HTTPException(409, '所选任务的成品文件不可用，请重新转换')
    except (OSError, RuntimeError):
        raise HTTPException(409, '所选任务的成品文件不可用，请重新转换') from None
    return path


def _title(name):
    """把书名变成可跨平台解压的文件/目录名；序号前缀由调用方添加。"""
    stem = Path(name).stem if isinstance(name, str) else ''
    stem = _BAD_NAME.sub('_', stem)
    stem = ' '.join(stem.split())
    stem = stem.strip(' .')
    if len(stem) > _MAX_TITLE:
        stem = stem[:_MAX_TITLE].rstrip(' .')
    return stem or '未命名'


def _collect(jobs, names, ids, kind):
    """在 jobs.lock 内调用：校验任务状态和成品，返回 [(标题, [(路径, 文件名)])]。"""
    if kind == 'all':
        required, optional = REQUIRED, ('formulas',)
    else:
        if kind not in names:
            raise HTTPException(400, '不支持的打包类型')
        required, optional = (kind,), ()
    entries = []
    for ident in ids:
        try:
            job = jobs.get(ident)
        except KeyError:
            raise HTTPException(404, '找不到所选任务，请刷新任务列表后重试') from None
        if job.get('status') != 'done':
            raise HTTPException(409, '只能打包已完成的任务，请等待所选任务全部完成')
        folder = jobs.root / ident
        chosen = []
        for file_kind in required:
            filename = names[file_kind]
            path = _artifact(folder, filename)
            if path is None:
                raise HTTPException(404, '所选任务缺少可下载的成品文件')
            chosen.append((path, filename))
        for file_kind in optional:
            filename = names.get(file_kind)
            if filename is None:
                continue
            path = _artifact(folder, filename)
            if path is not None:
                chosen.append((path, filename))
        entries.append((_title(job.get('name', '')), chosen))
    return entries


def _entries(kind, entries):
    """生成 (源文件, ZIP 内路径)；序号保证重名书名不冲突。"""
    for number, (title, chosen) in enumerate(entries, 1):
        prefix = f'{number:03d}-{title}'
        if kind == 'all':
            for path, filename in chosen:
                yield path, f'{prefix}/{filename}'
        else:
            path, filename = chosen[0]
            yield path, prefix + Path(filename).suffix


def _append(archive, source_path, arcname):
    """流式复制单个文件；O_NOFOLLOW 防止校验后文件被替换成链接。"""
    flags = (os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    fd = os.open(source_path, flags)
    try:
        info_fd = os.fstat(fd)
        if not stat.S_ISREG(info_fd.st_mode):
            raise OSError('成品文件不是常规文件')
        # PDF/EPUB/ZIP 通常已压缩，直接存储，避免大书重复压缩等待。
        compression = (zipfile.ZIP_STORED if source_path.suffix.lower() in ('.pdf', '.zip', '.epub')
                       else zipfile.ZIP_DEFLATED)
        info = zipfile.ZipInfo(arcname, date_time=time.localtime()[:6])
        info.compress_type = compression
        info.external_attr = 0o600 << 16
        # 已知大小才能让 zipfile 在单个文件接近/超过 4 GiB 时启用 ZIP64。
        info.file_size = info_fd.st_size
        with os.fdopen(fd, 'rb') as source:
            fd = -1
            with archive.open(info, 'w') as sink:
                shutil.copyfileobj(source, sink, _CHUNK)
    finally:
        if fd >= 0:
            os.close(fd)


def _write_archive(target, entries):
    with zipfile.ZipFile(target, 'w', allowZip64=True) as archive:
        for source_path, arcname in entries:
            _append(archive, source_path, arcname)


def _archive_name(kind, count):
    return f'电子书成品-{_LABELS[kind]}-{count}项.zip'


class _ArchiveResponse(FileResponse):
    """发送完成后删除临时 ZIP；客户端断开或发送异常时同样清理。"""

    def __init__(self, path, **kwargs):
        self._archive_path = path
        super().__init__(path, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            _remove(self._archive_path)


def mount_archives(app, jobs, files, read_json, *, ttl=PLAN_TTL, max_plans=MAX_PLANS,
                   max_tasks=MAX_TASKS):
    """挂载批量下载端点，返回供删除接口在 jobs.lock 内调用的同步 busy(ident)。"""
    if ttl <= 0 or max_plans < 1 or max_tasks < 1:
        raise ValueError('无效的下载计划配置')
    names = {kind: value[0] for kind, value in files.items() if kind in KINDS}
    if any(kind not in names for kind in REQUIRED):
        raise ValueError('下载文件映射不完整')
    plans = OrderedDict()
    active = {}
    slots = threading.BoundedSemaphore(2)

    def prune(now):
        for token in [token for token, plan in plans.items() if plan['expires'] <= now]:
            plans.pop(token, None)

    def prepare(body):
        if not isinstance(body, dict):
            raise HTTPException(400, '请提交要打包的任务和类型')
        ids = body.get('ids')
        kind = body.get('kind')
        if not isinstance(ids, list) or not ids:
            raise HTTPException(400, '请至少选择一个已完成的任务')
        if any(not isinstance(ident, str) or not _ID.fullmatch(ident) for ident in ids):
            raise HTTPException(400, '任务编号格式无效')
        if not isinstance(kind, str) or kind not in KINDS:
            raise HTTPException(400, '不支持的打包类型')
        unique = list(dict.fromkeys(ids))
        if len(unique) > max_tasks:
            raise HTTPException(400, f'一次最多打包 {max_tasks} 个任务')
        with jobs.lock:
            now = time.monotonic()
            prune(now)
            _collect(jobs, names, unique, kind)
            while len(plans) >= max_plans and plans:
                plans.popitem(last=False)
            token = secrets.token_urlsafe(32)
            while token in plans:
                token = secrets.token_urlsafe(32)
            plans[token] = {'ids': tuple(unique), 'kind': kind, 'expires': now + ttl}
        return {'url': f'/api/archives/{token}', 'count': len(unique)}

    def busy(ident):
        # 调用方（删除接口）持有 jobs.lock；本模块对 active 的修改也在该锁内。
        return bool(active.get(ident))

    @app.post('/api/archives')
    async def create(request: Request):
        return await run_in_threadpool(prepare, await read_json(request))

    @app.get('/api/archives/{token}')
    def download(token: str):
        now = time.monotonic()
        with jobs.lock:
            prune(now)
            plan = plans.get(token)
            if plan is None:
                raise HTTPException(404, '下载链接不存在或已过期，请重新生成')
            try:
                entries = _collect(jobs, names, plan['ids'], plan['kind'])
            except HTTPException:
                plans.pop(token, None)
                raise
            for ident in plan['ids']:
                active[ident] = active.get(ident, 0) + 1
        ids = plan['ids']
        try:
            with slots:
                temp = None
                try:
                    try:
                        fd, temp = tempfile.mkstemp(prefix='ebkit-archive-', suffix='.zip')
                        os.close(fd)
                    except OSError:
                        raise HTTPException(507, '无法创建下载包，请检查临时目录和可用磁盘空间') from None
                    try:
                        _write_archive(temp, _entries(plan['kind'], entries))
                    except OSError:
                        raise HTTPException(507, '无法生成下载包，请检查可用磁盘空间和任务目录权限') from None
                    except Exception:
                        raise HTTPException(500, '打包下载失败，请稍后重试') from None
                    return _ArchiveResponse(temp, media_type='application/zip',
                                            filename=_archive_name(plan['kind'], len(ids)))
                except BaseException:
                    if temp is not None:
                        _remove(temp)
                    raise
        finally:
            with jobs.lock:
                for ident in ids:
                    remaining = active.get(ident, 0) - 1
                    if remaining > 0:
                        active[ident] = remaining
                    else:
                        active.pop(ident, None)

    return busy
