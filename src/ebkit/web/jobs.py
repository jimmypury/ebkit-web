"""单进程 Web 服务，串行调度独立的转换子进程。"""
from __future__ import annotations

import json
import multiprocessing as mp
import re
import shutil
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from ebkit.infra.jsonio import atomic_write_text
from .job_state import SUMMARY_KEYS, load_job, save_job

ACTIVE = ('queued', 'running')


def page_range(value, total):
    if not isinstance(value, str) or len(value) > 16000:
        raise ValueError('请填写有效的页码范围')
    if not value.strip():
        return []
    pages = set()
    for part in re.split('[,，]', value):
        match = re.fullmatch(r'\s*([0-9]{1,4})(?:\s*[-–]\s*([0-9]{1,4}))?\s*', part)
        if not match:
            raise ValueError('页码格式有误，可填写 2, 5-8')
        start = int(match[1])
        end = int(match[2] or match[1])
        if not 1 <= start <= end <= total:
            raise ValueError(f'页码应从小到大，范围为 1 至 {total}')
        pages.update(range(start, end + 1))
    return sorted(pages)


def _prepare_source(folder, source, progress):
    """Keep the input immutable. Publish image and its page map together for retries."""
    from ebkit.conversion.ingest import InputError
    from ebkit.conversion.preprocess import prepare_pdf

    target = folder / 'prepared'
    if not target.exists():
        plan = json.loads((folder / 'preprocess.json').read_bytes())
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            stage = Path(temp) / 'result'
            stage.mkdir(mode=0o700)
            try:
                summary = prepare_pdf(source, stage / 'input.pdf', plan['pages'], plan['options'],
                                      lambda p, label: progress(min(30, int(p * .3)), label))
            except ValueError as error:
                raise InputError(str(error)) from None
            atomic_write_text(stage / 'geometry.json', json.dumps(summary, ensure_ascii=False, allow_nan=False))
            stage.rename(target)
    pdf = target / 'input.pdf'
    info = target / 'geometry.json'
    if pdf.resolve() != pdf or info.resolve() != info or not pdf.is_file() or not info.is_file():
        raise InputError('图像预处理副本不完整，请从原任务重新生成')
    return pdf, json.loads(info.read_bytes())


def _child(folder: Path, name: str, config: dict, pipe):
    from ebkit.conversion.ingest import InputError
    from ebkit.conversion.pipeline import convert

    def progress(percent, stage):
        pipe.send(('progress', percent, stage))

    try:
        output = folder / 'converting'
        output.mkdir(mode=0o700)
        source = folder / ('input' + Path(name).suffix.lower())
        engine = config.pop('layout_engine', 'auto')
        refresh = config.pop('refresh_pages', ())
        geometry = None
        report_progress = progress
        if (folder / 'preprocess.json').is_file():
            source, geometry = _prepare_source(folder, source, progress)

            def report_progress(percent, stage):
                progress(30 + int(percent * .70), stage)

        result = convert(source, output, name, config, report_progress, layout_engine=engine,
                         checkpoint_dir=folder / 'checkpoints', refresh_pages=refresh)
        if geometry is not None:
            result['preprocessing'] = geometry
        atomic_write_text(output / 'report.json', json.dumps(result, ensure_ascii=False, indent=2))
        pipe.send(('done', {k: result[k] for k in SUMMARY_KEYS}))
    except InputError as error:
        pipe.send(('failed', str(error)))
    except Exception as error:
        # 不把响应正文、路径、密钥或书页内容带入状态文件。
        pipe.send(('failed', f'转换未通过验证（{type(error).__name__}），请检查文件完整性和可用磁盘空间'))
    finally:
        pipe.close()


class Jobs:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.closing = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ebkit')
        self.entries = {}
        self.events = {}
        for folder in self.root.iterdir():
            if folder.is_symlink() or not re.fullmatch('[a-f0-9]{32}', folder.name):
                continue
            job = load_job(folder)
            if not job:
                continue
            self.entries[folder.name] = job
            if job['status'] in ACTIVE:
                try:
                    self._update(folder.name, status='failed', stage='处理已中断',
                                 error='上次服务意外停止，可确认模型设置后从检查点继续')
                except (OSError, ValueError):
                    self.entries[folder.name] = {**job, 'status': 'failed', 'damaged': True,
                                                 'error': '无法写入任务状态，请检查文件权限及剩余空间'}

    def close(self):
        self.closing.set()
        with self.lock:
            for event in self.events.values():
                event.set()
        self.pool.shutdown(wait=True)

    def list(self):
        with self.lock:
            return sorted(self.entries.values(), key=lambda j: j['created_at'], reverse=True)

    def get(self, ident):
        with self.lock:
            return self.entries[ident]

    def _update(self, ident, **changes):
        with self.lock:
            job = {**self.entries.get(ident, {}), **changes}
            # 页面检查点由子进程独立提交。重启后等待用户确认再继续。
            if 'status' in changes:
                save_job(self.root / ident, job)
            self.entries[ident] = job
            return job

    def submit(self, ident, name, config, *, local_reflow=False, refresh_pages=None, incremental=False):
        with self.lock:
            previous = self.entries.get(ident, {})
            if previous:
                if previous['status'] not in ('failed', 'cancelled'):
                    raise ValueError('只能重试失败或已取消的任务')
                if previous.get('damaged'):
                    raise ValueError('该任务需要修复，请保留原文件并检查任务记录')
                folder = self.root / ident
                source = folder / ('input' + Path(name).suffix.lower())
                if source.resolve() != source or not source.is_file():
                    raise ValueError('任务缺少原始文件，请重新上传')
                if (folder / 'proof').exists() or (folder / 'output' / 'report.json').exists():
                    raise ValueError('检测到已有成品或校订，请检查任务状态以免覆盖')
                refresh_pages = previous.get('refresh_pages', [])
                incremental = previous.get('incremental', False)
            job = self._update(ident, id=ident, name=name, status='queued', stage='等待处理',
                               local_reflow=local_reflow, incremental=incremental, refresh_pages=refresh_pages or [],
                               created_at=datetime.now(timezone.utc).isoformat(),
                               progress=0, report=None, error=None)
            event = self.events[ident] = threading.Event()
            if local_reflow:
                policy = config.get('ocr', {})
                config = {'layout_engine': config.get('layout_engine', 'auto')}
                if policy.get('engine') in ('deepseek-ocr-2', 'glm-ocr', 'hybrid'):
                    config['ocr'] = {'engine': policy['engine'], 'fallback': policy.get('fallback', True)}
                    if 'resident' in policy:
                        config['ocr']['resident'] = policy['resident']
            config = {**config, 'refresh_pages': refresh_pages or []}
            self.pool.submit(self._run, ident, name, config, event)
            return job

    def reflow(self, ident, config):
        """以既有成品作为只读输入，原任务和重排任务可独立保留或删除。"""
        with self.lock:
            old = self.get(ident)
            if old['status'] != 'done':
                raise ValueError('请等待原任务完成后再重排')
            pdf = self.root / ident / 'output' / 'book.pdf'
            if pdf.resolve() != pdf or not pdf.is_file():
                raise ValueError('原任务 PDF 不存在')
            new_id = uuid.uuid4().hex
            folder = self.root / new_id
            folder.mkdir(mode=0o700)
            source = folder / 'input.pdf'
            try:
                source.hardlink_to(pdf)
            except OSError:
                shutil.copyfile(pdf, source)
            name = Path(old['name']).stem.removesuffix(' · 重排')[:245] + ' · 重排.pdf'
            return self.submit(new_id, name, config, local_reflow=True)

    def preprocess(self, ident, config, pages, options):
        """Queue a local-only derivative. Splitting changes physical page numbers."""
        with self.lock:
            old = self.get(ident)
            pdf = self.root / ident / 'output' / 'book.pdf'
            if old['status'] != 'done' or pdf.resolve() != pdf or not pdf.is_file():
                raise ValueError('原任务 PDF 不可用')
            new_id = uuid.uuid4().hex
            folder = self.root / new_id
            folder.mkdir(mode=0o700)
            source = folder / 'input.pdf'
            try:
                source.hardlink_to(pdf)
            except OSError:
                shutil.copyfile(pdf, source)
            atomic_write_text(folder / 'preprocess.json', json.dumps(
                dict(pages=pages, options=options), ensure_ascii=False, allow_nan=False))
            name = Path(old['name']).stem.removesuffix(' · 图像处理')[:240] + ' · 图像处理.pdf'
            return self.submit(new_id, name, config, local_reflow=True)

    def incremental(self, ident, config, pages):
        """Start from the original, never from a proofread artifact or its mutable draft."""
        from ebkit.conversion.checkpoints import copy_checkpoints

        with self.lock:
            old = self.get(ident)
            if old['status'] != 'done':
                raise ValueError('请先完成原任务')
            refresh = page_range(pages, old['report']['pages'])
            # Previously forced scans must be replayed on derived tasks even
            # when the original PDF has a complete but incorrect hidden layer.
            forced = sorted(set(refresh).union(old.get('refresh_pages', [])))
            suffix = Path(old['name']).suffix.lower()
            source = self.root / ident / ('input' + suffix)
            if (source.parent / 'preprocess.json').is_file():
                source = source.parent / 'prepared' / 'input.pdf'
            if suffix not in ('.zip', '.pdf') or source.resolve() != source or not source.is_file():
                raise ValueError('原始上传文件缺失，请重新上传')
            new_id = uuid.uuid4().hex
            folder = self.root / new_id
            folder.mkdir(mode=0o700)
            target = folder / source.name
            try:
                target.hardlink_to(source)
            except OSError:
                shutil.copyfile(source, target)
            copy_checkpoints(self.root / ident / 'checkpoints', folder / 'checkpoints', set(refresh))
            name = Path(old['name']).stem.removesuffix(' · 增量')[:245] + ' · 增量' + suffix
            return self.submit(new_id, name, config, incremental=True, refresh_pages=forced,
                               local_reflow=old.get('local_reflow', False))

    def cancel(self, ident):
        with self.lock:
            job = self.get(ident)
            if job['status'] not in ACTIVE:
                raise ValueError('该任务已结束')
            self.events[ident].set()
            if job['status'] == 'queued':
                self.events.pop(ident)
                return self._update(ident, status='cancelled', stage='已取消')
            return self._update(ident, stage='正在取消')

    def delete(self, ident):
        with self.lock:
            if self.get(ident)['status'] in ACTIVE:
                raise ValueError('请先取消任务')
            folder = self.root / ident
            if not re.fullmatch('[a-f0-9]{32}', ident) or folder.resolve() != folder:
                raise ValueError('任务路径无效')
            shutil.rmtree(folder)
            del self.entries[ident]

    def _run(self, ident, name, config, event):
        with self.lock:
            if self.events.get(ident) is not event:
                return
            try:
                self._update(ident, status='running', stage='启动转换')
            except (OSError, ValueError):
                self.events.pop(ident, None)
                self.entries[ident] = {**self.entries[ident], 'status': 'failed', 'stage': '启动失败',
                                       'error': '无法保存任务状态，请检查磁盘和权限'}
                return
        folder = self.root / ident
        ctx = mp.get_context('spawn')
        rx, tx = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=_child, args=(folder, name, config, tx), daemon=True)
        result = dict(status='failed', stage='处理失败', error='转换进程异常退出，请检查文件或内存')
        try:
            output = folder / 'converting'
            if output.exists():
                if output.resolve() != output or folder.parent != self.root:
                    raise ValueError('无效的输出目录')
                shutil.rmtree(output)
            if event.is_set():
                return
            proc.start()
            tx.close()
            last = time.monotonic()
            while not event.is_set():
                if time.monotonic() - last > 600:
                    result['error'] = '单个处理步骤超过 10 分钟，请检查页面或模型服务'
                    break
                if not rx.poll(0.15):
                    continue
                msg = rx.recv()
                last = time.monotonic()
                if msg[0] == 'progress':
                    self._update(ident, progress=msg[1], stage=msg[2])
                elif msg[0] == 'done':
                    result = dict(status='done', stage='转换完成', report=msg[1], progress=100)
                    break
                else:
                    result['error'] = msg[1]
                    break
        except (EOFError, OSError, ValueError, RuntimeError):
            pass
        finally:
            tx.close()
            rx.close()
            if proc.pid:
                if result['status'] == 'done':
                    proc.join(timeout=2)
                if proc.is_alive():
                    proc.kill()
                proc.join()
                proc.close()
            with self.lock:
                if event.is_set():
                    result = dict(status='cancelled', stage='已取消')
                elif result['status'] == 'done':
                    # Publish only the fully verified set. A pre-checkpoint job may
                    # still have partial artifacts in output/ from an old attempt.
                    try:
                        destination = folder / 'output'
                        if destination.exists():
                            if (destination.resolve() != destination or (destination / 'report.json').exists()
                                    or (folder / 'proof').exists()):
                                raise OSError('已有成品或校订')
                            destination.rename(folder / ('interrupted-' + uuid.uuid4().hex))
                        output.rename(destination)
                    except OSError:
                        result = dict(status='failed', stage='保存成品失败', error='请检查输出目录和可用空间，检查点已保留')
                self.events.pop(ident, None)
                try:
                    self._update(ident, **result)
                except (OSError, ValueError):
                    self.entries[ident] = {**self.entries[ident], **result, 'error': '无法写入任务状态，请检查磁盘和权限'}
