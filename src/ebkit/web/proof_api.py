"""校订 API。页面读取和导出使用隔离进程，避免 Web 线程并发调用 MuPDF。"""
from __future__ import annotations

import multiprocessing as mp
import tempfile
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException, Request, Response
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from ebkit.conversion.models import ModelError
from .batch import mount_batch
from .editor_api import mount_editors
from .history import mount_history
from .proof_store import ProofStore, check, string, validate_box
from .quality import mount_quality


def _worker(tx, output, action, arg):
    from ebkit.conversion.proof import export_review, extract_region, load_page

    try:
        if action == 'export':
            target, draft = arg
            export_review(output, target, draft, lambda p, label: tx.send(('progress', p, label)))
            tx.send(('done', None))
        elif action == 'extract':
            tx.send(('done', extract_region(output, *arg)))
        elif action == 'formula':
            from ebkit.conversion.formula import preview_formula
            tx.send(('done', preview_formula(output, *arg)))
        elif action in ('table', 'preprocess'):
            if action == 'table':
                from ebkit.conversion.table_grid import analyze as process_editor
            else:
                from ebkit.conversion.preprocess import preview as process_editor
            try:
                tx.send(('done', process_editor(output, *arg)))
            except ValueError as error:
                tx.send(('invalid', str(error)))
        else:
            result = load_page(output, arg, action == 'image')
            tx.send(('done', result if action == 'image' else None))
    except ModelError as exc:
        tx.send(('ocr_error', str(exc)))
    except Exception as exc:
        tx.send(('failed', type(exc).__name__))
    finally:
        tx.close()


def _process(output, action, arg, *, progress=None, closing=None):
    ctx = mp.get_context('spawn')
    rx, tx = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_worker, args=(tx, output, action, arg), daemon=True)
    try:
        proc.start()
        tx.close()
        last = time.monotonic()
        while time.monotonic() - last < 180:
            if closing and closing.is_set():
                raise RuntimeError('服务关闭，导出中断')
            if not rx.poll(.2):
                continue
            msg = rx.recv()
            if msg[0] == 'done':
                proc.join(2)
                return msg[1]
            if msg[0] == 'ocr_error':
                raise HTTPException(422, msg[1])
            if msg[0] == 'invalid':
                raise HTTPException(400, msg[1])
            if msg[0] == 'failed':
                raise RuntimeError(f'校订处理失败（{msg[1]}），请检查页面和校订内容')
            last = time.monotonic()
            progress(msg[1], msg[2])
        raise RuntimeError('单页处理超时')
    finally:
        tx.close()
        rx.close()
        if proc.pid:
            if proc.is_alive():
                proc.kill()
            proc.join()
            proc.close()


def mount_proof(app, jobs, static, files, read_json, settings):
    root = '/api/jobs/{ident}/proof'
    exports = {}
    reading = Counter()
    # 限制高内存页渲染的同时请求数。仅在短暂的状态更新期间持有 jobs.lock。
    slots = threading.BoundedSemaphore(2)

    def busy(ident):
        return reading[ident] or exports.get(ident, {}).get('status') in ('queued', 'running')

    def store(ident):
        try:
            job = jobs.get(ident)
        except KeyError:
            raise HTTPException(404, '任务不存在') from None
        if job['status'] != 'done':
            raise HTTPException(409, '请等待转换完成后校订')
        folder = jobs.root / ident
        if folder.resolve() != folder or (folder/'output').resolve() != folder/'output':
            raise HTTPException(404, '无效的任务目录')
        return ProofStore(folder, job)

    @contextmanager
    def reading_page(ident, n):
        with jobs.lock:
            state = store(ident)
            state.original(n)
            reading[ident] += 1
        try:
            with slots:
                yield state
        except (EOFError, RuntimeError, OSError):
            raise HTTPException(422, '无法读取该页，请检查本地文件或重试') from None
        finally:
            with jobs.lock:
                reading[ident] -= 1
                if not reading[ident]:
                    del reading[ident]

    @app.get('/proof/{ident}')
    def editor(ident: str):
        store(ident)
        return FileResponse(static / 'proof.html')

    @app.get(root)
    def overview(ident: str):
        with jobs.lock:
            state = store(ident)
            return state.public(state.load())

    @app.get(root + '/pages/{n}')
    def page(ident: str, n: int):
        with reading_page(ident, n) as state:
            if not state.original(n).is_file():
                _process(state.output, 'blocks', n)
            with jobs.lock:
                return state.page(n)

    @app.get(root + '/pages/{n}/image')
    def image(ident: str, n: int):
        with reading_page(ident, n) as state:
            return Response(_process(state.output, 'image', n), media_type='image/jpeg')

    def extract(ident, n, data):
        check(isinstance(data, dict) and data.get('mode') in ('pdf', 'ocr'), '请选择文字层或 OCR')
        box = validate_box(data.get('box'))
        config = None
        if data['mode'] == 'ocr':
            with settings.lock:
                if ('revision' in data or data.get('engine') == 'remote') and data.get('revision') != settings.revision:
                    raise HTTPException(409, 'OCR 设置已变更，请重新读取设置后再试')
                config = settings.for_crop(data)
        with reading_page(ident, n) as state:
            return _process(state.output, 'extract', (n, box, data['mode'], config))

    @app.post(root + '/pages/{n}/extract')
    async def extract_text(ident: str, n: int, request: Request):
        return await run_in_threadpool(extract, ident, n, await read_json(request))

    def formula(ident, n, data):
        check(isinstance(data, dict) and data.get('action') in ('source', 'recognize', 'render'),
              '无效的公式操作')
        box = validate_box(data.get('box'))
        inline = data.get('inline', False)
        check(type(inline) is bool, '行内标志格式有误')
        latex = string(data.get('latex', ''), 2000)
        check(data['action'] != 'render' or latex.strip(), '请先输入 LaTeX')
        with reading_page(ident, n) as state:
            return _process(state.output, 'formula', (n, box, data['action'], latex, inline))

    @app.post(root + '/pages/{n}/formula')
    async def preview(ident: str, n: int, request: Request):
        return await run_in_threadpool(formula, ident, n, await read_json(request))

    def update(ident, data, reset):
        with jobs.lock:
            return store(ident).save(data, reset)

    @app.put(root)
    async def save(ident: str, request: Request):
        return await run_in_threadpool(update, ident, await read_json(request), False)

    @app.post(root + '/reset')
    async def reset(ident: str, request: Request):
        return await run_in_threadpool(update, ident, await read_json(request), True)

    def run_export(ident, state, draft):
        mode = draft['pdf_mode']
        destination = state.export_dir(draft['revision'], mode)

        def show(pct, stage, status='running', error=None):
            with jobs.lock:
                exports[ident] = dict(revision=draft['revision'], status=status,
                                      stage=stage, progress=pct, error=error, pdf_mode=mode)
                if status == 'done':
                    exports[ident]['has_formulas'] = (destination / 'formulas.zip').is_file()

        show(1, '准备导出')
        try:
            state.exports.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=state.exports) as work:
                target = Path(work) / 'result'
                target.mkdir(mode=0o700)
                _process(state.output, 'export', (target, draft), progress=show, closing=jobs.closing)
                target.rename(destination)
            show(100, '校订版已生成', 'done')
        except Exception as exc:
            message = str(exc) if isinstance(exc, RuntimeError) else '导出失败，请检查文件和可用空间'
            show(0, '导出失败', 'failed', message)

    @app.post(root + '/export', status_code=202)
    async def export(ident: str, request: Request):
        body = await read_json(request)
        with jobs.lock:
            state = store(ident)
            draft = state.current(body)
            rev = draft['revision']
            mode = body.get('pdf_mode', 'preserve')
            destination = state.export_dir(rev, mode)
            draft['pdf_mode'] = mode
            current = exports.get(ident, {})
            if current.get('status') in ('queued', 'running'):
                if current['revision'] != rev or current['pdf_mode'] != mode:
                    raise HTTPException(409, '上一版仍在导出，请完成后再导出其他版本或模式')
                return current
            if (destination / 'report.json').is_file():
                return dict(revision=rev, pdf_mode=mode, status='done', progress=100, stage='校订版已生成', error=None,
                            has_formulas=(destination / 'formulas.zip').is_file())
            pending = dict(revision=rev, pdf_mode=mode, status='queued', progress=0, stage='等待导出', error=None)
            exports[ident] = pending
            jobs.pool.submit(run_export, ident, state, draft)
            return pending

    @app.get(root + '/export')
    def export_status(ident: str, pdf_mode: str = 'preserve'):
        with jobs.lock:
            state = store(ident)
            if ident in exports and exports[ident]['pdf_mode'] == pdf_mode:
                return exports[ident]
            rev = state.load()['revision']
            destination = state.export_dir(rev, pdf_mode)
            if (destination / 'report.json').is_file():
                return dict(revision=rev, pdf_mode=pdf_mode, status='done', progress=100, stage='校订版已生成', error=None,
                            has_formulas=(destination / 'formulas.zip').is_file())
            return dict(revision=rev, pdf_mode=pdf_mode, status='idle', progress=0, stage='尚未导出', error=None)

    @app.get(root + '/exports/{revision}/{kind}')
    def download(ident: str, revision: int, kind: str, pdf_mode: str = 'preserve'):
        state = store(ident)
        if kind not in files or revision < 0:
            raise HTTPException(404, '无此校订版')
        name, media_type = files[kind]
        edition = state.export_dir(revision, pdf_mode)
        path = edition / name
        if path.resolve() != path or not path.is_file():
            raise HTTPException(404, '校订版尚未生成')
        title = Path(state.name).stem[:60]
        return FileResponse(path, media_type=media_type, filename=f'{title}-校订-v{edition.name}{path.suffix}')

    mount_history(app, root, jobs, store, read_json)
    mount_batch(app, root, jobs, store, read_json)
    mount_quality(app, root, jobs, store, read_json)
    mount_editors(app, root, jobs, store, reading_page, _process, settings, read_json)
    return busy
