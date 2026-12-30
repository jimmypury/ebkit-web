"""本机单用户 API。只暴露静态资源、任务校订数据与验证完成的产物。"""
from __future__ import annotations

import argparse
import re
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ebkit.conversion.models import ModelError, probe
from .job_archives import mount_archives
from .jobs import Jobs
from .proof_api import mount_proof
from .settings import Settings

STATIC = Path(__file__).with_name('static')
MAX_UPLOAD = 512 * 1024**2
FILES = {'pdf': ('book.pdf', 'application/pdf'), 'epub': ('book.epub', 'application/epub+zip'),
         'report': ('report.json', 'application/json'), 'formulas': ('formulas.zip', 'application/zip')}


def _store_upload(upload, dest, suffix):
    if not upload.size or upload.size > MAX_UPLOAD:
        raise HTTPException(413, '文件为空或超过 512 MiB')
    header = upload.file.read(1024)
    if ((suffix == '.pdf' and b'%PDF-' not in header) or
            (suffix == '.zip' and not header.startswith((b'PK\x03\x04', b'PK\x05\x06')))):
        raise HTTPException(400, '文件内容与扩展名不符，请上传 PDF 或图片 ZIP')
    upload.file.seek(0)
    dest.parent.mkdir(mode=0o700)
    with dest.open('xb') as sink:
        shutil.copyfileobj(upload.file, sink, length=1024*1024)


async def _json(request):
    try:
        return await request.json()
    except (ValueError, UnicodeError):
        raise HTTPException(400, '配置需要有效的 JSON') from None


def create_app(home: Path | None = None, env: Path | None = None):
    home = (home or Path('.ebkit-web')).resolve()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings = Settings(home, env or Path('.env'))
    jobs = Jobs(home / 'jobs')

    def require_current(request):
        if request.headers.get('x-ebkit-settings') != settings.revision:
            raise HTTPException(409, '模型设置已变更，请刷新页面确认发送范围后重试')

    @asynccontextmanager
    async def lifespan(app):
        yield
        jobs.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['localhost', '127.0.0.1'])

    @app.middleware('http')
    async def protect(request: Request, call_next):
        if request.method not in ('GET', 'HEAD'):
            origin = request.headers.get('origin')
            if request.headers.get('x-ebkit') != '1' or (origin and origin != str(request.base_url).rstrip('/')):
                return JSONResponse({'detail': '只接受本机同源请求'}, status_code=403)
            length = request.headers.get('content-length', '0' if request.method == 'DELETE' else '')
            if not length.isdigit() or len(length) > 12 or 'transfer-encoding' in request.headers:
                return JSONResponse({'detail': '请提供确定的请求长度'}, status_code=411)
            maximum = MAX_UPLOAD + 65536 if request.url.path == '/api/jobs' else 32768
            if ((request.method == 'PUT' and request.url.path.endswith('/proof')) or
                    (request.method == 'POST' and request.url.path.endswith(('/table', '/table/export')))):
                maximum = 8 * 1024**2
            if int(length) > maximum:
                return JSONResponse({'detail': '上传文件或请求过大'}, status_code=413)
        response = await call_next(request)
        response.headers['Content-Security-Policy'] = ("default-src 'self'; script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    @app.exception_handler(ModelError)
    async def config_error(request, exc):
        return JSONResponse({'detail': str(exc)}, status_code=400)

    @app.get('/')
    def index():
        return FileResponse(STATIC / 'index.html')

    app.mount('/static', StaticFiles(directory=STATIC), name='static')
    proof_busy = mount_proof(app, jobs, STATIC, FILES, _json, settings)
    archive_busy = mount_archives(app, jobs, FILES, _json)

    @app.get('/api/settings')
    def get_settings():
        return settings.public()

    @app.put('/api/settings')
    async def put_settings(request: Request):
        body = await _json(request)
        with settings.lock:
            require_current(request)
            return settings.save(body)

    @app.post('/api/test/{role}')
    async def test(role: str, request: Request):
        body = await _json(request)
        with settings.lock:
            require_current(request)
            cfg = settings.for_test(role, body)
        if role == 'ocr':
            from ebkit.conversion.ocr import probe as probe_ocr
            return {'ok': True, 'message': await run_in_threadpool(probe_ocr, cfg)}
        return {'ok': True, 'message': await run_in_threadpool(probe, role, cfg)}

    @app.get('/api/jobs')
    def listing():
        return {'jobs': jobs.list()}

    @app.post('/api/jobs', status_code=202)
    async def upload(request: Request):
        with settings.lock:
            require_current(request)
            config = settings.snapshot()
        async with request.form(max_files=1, max_fields=0) as form:
            file = form.get('file')
            if not isinstance(file, UploadFile):
                raise HTTPException(400, '请选择一份 PDF 或图片 ZIP')
            name = (file.filename or '').replace('\\', '/').split('/')[-1].strip()
            suffix = Path(name).suffix.lower()
            if suffix not in ('.pdf', '.zip') or not name.isprintable() or len(name) > 255:
                raise HTTPException(400, '仅支持后缀为 PDF 或 ZIP 的书籍文件')
            ident = request.headers.get('x-ebkit-upload') or uuid.uuid4().hex
            if not re.fullmatch('[a-f0-9]{32}', ident):
                raise HTTPException(400, '无效的上传标识')
            dest = jobs.root / ident / ('input' + suffix)
            if dest.parent.exists():
                try:
                    old = jobs.get(ident)
                except KeyError:
                    raise HTTPException(409, '该上传仍在保存，请刷新查看任务') from None
                if old['name'] != name:
                    raise HTTPException(409, '该上传标识已使用')
                return old
            try:
                await run_in_threadpool(_store_upload, file, dest, suffix)
                return jobs.submit(ident, name, config)
            except FileExistsError:
                raise HTTPException(409, '请勿重复提交同一次上传') from None
            except OSError:
                raise HTTPException(507, '无法保存上传文件，请检查可用磁盘空间') from None

    def find(ident):
        try:
            return jobs.get(ident)
        except KeyError:
            raise HTTPException(404, '找不到这个任务') from None

    @app.get('/api/jobs/{ident}')
    def detail(ident: str):
        return find(ident)

    @app.post('/api/jobs/{ident}/incremental', status_code=202)
    async def incremental(ident: str, request: Request):
        body = await _json(request)
        if not isinstance(body, dict):
            raise HTTPException(400, '请提交增量转换选项')
        job = find(ident)
        with settings.lock:
            require_current(request)
            config = settings.snapshot(local=bool(job.get('local_reflow')))
        if ('vision' in config or 'decision' in config) and body.get('confirm_remote') is not True:
            raise HTTPException(400, '请确认增量任务使用远程服务及可能重复计费')
        try:
            return await run_in_threadpool(jobs.incremental, ident, config, body.get('pages', ''))
        except KeyError:
            raise HTTPException(404, '原任务不存在') from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(507, '无法复制检查点，请检查磁盘空间和任务目录权限') from None

    @app.post('/api/jobs/{ident}/{action}')
    def manage(ident: str, action: str, request: Request):
        with jobs.lock:
            job = find(ident)
            try:
                if action == 'cancel':
                    return jobs.cancel(ident)
                if action == 'reflow':
                    return jobs.reflow(ident, settings.snapshot(local=True))
                if action == 'retry':
                    if job.get('local_reflow'):
                        return jobs.submit(ident, job['name'], settings.snapshot(local=True), local_reflow=True)
                    with settings.lock:
                        require_current(request)
                        config = settings.snapshot()
                        if ('vision' in config or 'decision' in config) and request.headers.get('x-ebkit-confirm-remote') != '1':
                            raise HTTPException(400, '请先确认继续转换可能产生远程费用')
                        return jobs.submit(ident, job['name'], config)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
        raise HTTPException(404, '不支持的任务操作')

    @app.delete('/api/jobs/{ident}')
    def remove(ident: str):
        with jobs.lock:
            find(ident)
            if archive_busy(ident):
                raise HTTPException(409, '该任务正在打包下载，请稍后再删除')
            if proof_busy(ident):
                raise HTTPException(409, '该任务正在读取校订页面或导出，请稍后再删除')
            try:
                jobs.delete(ident)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            return {'ok': True}

    @app.get('/api/jobs/{ident}/download/{kind}')
    def download(ident: str, kind: str):
        job = find(ident)
        if job['status'] != 'done' or kind not in FILES:
            raise HTTPException(404, '没有可下载的文件')
        filename, media = FILES[kind]
        path = jobs.root / ident / 'output' / filename
        if path.resolve() != path or not path.is_file():
            raise HTTPException(404, '结果文件不存在')
        return FileResponse(path, media_type=media, filename=Path(job['name']).stem + Path(filename).suffix)

    return app


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description='ebkit 本机电子书转换工作台')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--data-dir', type=Path, default=Path('.ebkit-web'))
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    args = parser.parse_args()
    uvicorn.run(create_app(args.data_dir, args.env_file), host='127.0.0.1', port=args.port,
                proxy_headers=False, access_log=False)


if __name__ == '__main__':
    main()
