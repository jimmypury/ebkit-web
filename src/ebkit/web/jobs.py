"""单进程 Web 服务，串行调度独立的转换子进程。"""
from __future__ import annotations

import json
import multiprocessing as mp
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from ebkit.infra.jsonio import atomic_write_text

ACTIVE = ('queued', 'running')
SUMMARY = ('pages', 'ocr_pages', 'bookmarks', 'warnings', 'vision_calls', 'decision_calls',
           'outline_source', 'text_pages', 'epub_layout', 'layout_engine', 'layout_model_pages', 'formula_summary',
           'ocr_summary')


def _child(folder: Path, name: str, config: dict, pipe):
    from ebkit.conversion.ingest import InputError
    from ebkit.conversion.pipeline import convert

    def progress(percent, stage):
        pipe.send(('progress', percent, stage))

    try:
        output = folder / 'output'
        output.mkdir(mode=0o700)
        source = folder / ('input' + Path(name).suffix.lower())
        engine = config.pop('layout_engine', 'auto')
        result = convert(source, output, name, config, progress, layout_engine=engine)
        atomic_write_text(output / 'report.json', json.dumps(result, ensure_ascii=False, indent=2))
        pipe.send(('done', {k: result[k] for k in SUMMARY}))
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
            path = folder / 'job.json'
            if not path.is_file():
                continue
            job = json.loads(path.read_text('utf-8'))
            if job['id'] != folder.name:
                continue
            self.entries[folder.name] = job
            if job['status'] in ACTIVE:
                self._update(folder.name, status='failed', stage='处理已中断',
                             error='上次服务意外停止，请确认模型设置后重试')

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
            # 运行中的细粒度页进度仅在内存，进程重启后不会自行续费。
            if 'status' in changes:
                atomic_write_text(self.root / ident / 'job.json', json.dumps(job, ensure_ascii=False))
            self.entries[ident] = job
            return job

    def submit(self, ident, name, config, *, local_reflow=False):
        with self.lock:
            if ident in self.entries and self.get(ident)['status'] not in ('failed', 'cancelled'):
                raise ValueError('只能重试失败或已取消的任务')
            job = self._update(ident, id=ident, name=name, status='queued', stage='等待处理',
                               local_reflow=local_reflow,
                               created_at=datetime.now(timezone.utc).isoformat(),
                               progress=0, report=None, error=None)
            event = self.events[ident] = threading.Event()
            if local_reflow:
                policy = config.get('ocr', {})
                config = {'layout_engine': config.get('layout_engine', 'auto')}
                if policy.get('engine') in ('deepseek-ocr-2', 'glm-ocr'):
                    config['ocr'] = {'engine': policy['engine'], 'fallback': policy.get('fallback', True)}
            self.pool.submit(self._run, ident, name, config, event)
            return job

    def reflow(self, ident, config):
        """以既有成品作为只读输入，原任务和重排任务可独立保留或删除。"""
        import uuid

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
            name = Path(old['name']).stem.removesuffix(' · 重排') + ' · 重排.pdf'
            return self.submit(new_id, name, config, local_reflow=True)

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
            self._update(ident, status='running', stage='启动转换')
        folder = self.root / ident
        ctx = mp.get_context('spawn')
        rx, tx = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=_child, args=(folder, name, config, tx), daemon=True)
        result = dict(status='failed', stage='处理失败', error='转换进程异常退出，请检查文件或内存')
        try:
            output = folder / 'output'
            if output.exists():
                if output.resolve() != output or folder.parent != self.root:
                    raise ValueError('无效的输出目录')
                shutil.rmtree(output)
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
                self.events.pop(ident, None)
                self._update(ident, **result)
