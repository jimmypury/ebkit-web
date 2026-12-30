"""Proof editor extensions sharing the existing local-only worker and job locks."""
from __future__ import annotations

from fastapi import HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from ebkit.conversion.table_export import MIME, export_table

from .jobs import page_range
from .proof_store import check, number, validate_box


def selected_pages(body, total):
    scope = body.get('scope')
    if scope == 'current':
        return [number(body.get('page'), total)]
    if scope == 'range':
        pages = page_range(body.get('pages'), total)
    elif scope in ('odd', 'even', 'all'):
        pages = list(range(2 if scope == 'even' else 1, total + 1, 1 if scope == 'all' else 2))
    else:
        raise ValueError('请选择处理页面范围')
    if not pages:
        raise ValueError('请至少选择一页')
    return pages


def mount_editors(app, root, jobs, store, reading_page, process, settings, read_json):
    async def payload(request):
        data = await read_json(request)
        check(isinstance(data, dict), '请提交编辑参数')
        return data

    def preview(ident, n, action, data):
        if action == 'table':
            check(data.get('action') in ('detect', 'recognize'), '无效的表格分析操作')
            validate_box(data.get('box'))
        with reading_page(ident, n) as state:
            return process(state.output, action, (n, data))

    @app.post(root + '/pages/{n}/table')
    async def table(ident: str, n: int, request: Request):
        return await run_in_threadpool(preview, ident, n, 'table', await payload(request))

    @app.post(root + '/pages/{n}/preprocess')
    async def image(ident: str, n: int, request: Request):
        data = await payload(request)
        return await run_in_threadpool(preview, ident, n, 'preprocess', data.get('options'))

    def enqueue(ident, data):
        from ebkit.conversion.preprocess import validate_options

        try:
            options = validate_options(data.get('options'))
            config = settings.snapshot(local=True)
            with jobs.lock:
                state = store(ident)
                state.current(data)
                pages = selected_pages(data, state.total)
                if options['split'] != 'none' and state.total + len(pages) > 3000:
                    raise ValueError('拆分后的总页数超过 3000 页，请减少处理页数')
                return jobs.preprocess(ident, config, pages, options)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        except OSError:
            raise HTTPException(507, '无法创建图像处理副本，请检查本机存储') from None

    @app.post(root + '/preprocess', status_code=202)
    async def preprocess(ident: str, request: Request):
        return await run_in_threadpool(enqueue, ident, await payload(request))

    @app.post(root + '/table/export')
    async def download(ident: str, request: Request):
        data = await payload(request)
        store(ident)
        fmt = data.get('format')
        try:
            result = await run_in_threadpool(export_table, data.get('rows'), data.get('grid'), fmt)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        return Response(result, media_type=MIME[fmt], headers={
            'Content-Disposition': f'attachment; filename="table.{fmt}"'})
