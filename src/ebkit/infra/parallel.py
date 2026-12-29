"""有界并行执行器：每个任务独立进程 + 硬超时（规格 12.1、13.2、ARCH-07）。

为什么不用 `ProcessPoolExecutor`：需要「单任务超时后强制回收」，而 Pool 无法
终止已在运行的任务。这里为每个任务派生独立进程，父进程负责超时与 kill，
单个损坏文件既不会挂死批次，也不会污染其他任务的内存。
"""

from __future__ import annotations

import multiprocessing as mp
import os
import time
from dataclasses import dataclass
from multiprocessing.connection import Connection
from typing import Any, Callable, Iterable, Iterator


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    key: str
    ok: bool
    value: Any = None
    error: str | None = None
    error_kind: str | None = None  # timeout / crash / exception
    duration_ms: int = 0


def _worker(func: Callable[..., Any], payload: Any, conn: Connection) -> None:  # pragma: no cover - 子进程
    """子进程入口：结果经单向 Pipe 回传，不依赖需要 SemLock 的 Queue。"""
    try:
        try:
            message = ("ok", func(payload))
        except BaseException as exc:  # noqa: BLE001 - 子进程内必须兜住一切
            message = ("error", f"{type(exc).__name__}: {exc}")
        try:
            conn.send(message)
        except BaseException as exc:  # noqa: BLE001 - 返回值可能不可 pickle
            # Connection.send 先 pickle 再写管道：序列化失败时尚无字节写出，可改发错误摘要。
            try:
                conn.send(("error", f"{type(exc).__name__}: {exc}"))
            except BaseException:  # noqa: BLE001 - 父进程已超时并关闭管道
                pass
    finally:
        conn.close()


def run_parallel(
    func: Callable[[Any], Any],
    items: Iterable[tuple[str, Any]],
    *,
    workers: int = 2,
    timeout_seconds: float | None = 600.0,
    ctx_method: str = "spawn",
    poll_interval: float = 0.05,
) -> Iterator[TaskOutcome]:
    """逐个产出结果（完成顺序）。

    `items` 为 `(key, payload)`；`payload` 必须可 pickle。
    """
    ctx = mp.get_context(ctx_method)
    pending = list(items)
    running: list[tuple[str, Any, Connection, float]] = []  # (key, proc, conn, started)
    idx = 0

    def spawn_next() -> None:
        nonlocal idx
        key, payload = pending[idx]
        idx += 1
        recv_conn, send_conn = ctx.Pipe(duplex=False)
        proc = ctx.Process(target=_worker, args=(func, payload, send_conn), daemon=True)
        try:
            proc.start()
        except BaseException:
            recv_conn.close()
            send_conn.close()
            raise
        # 父进程关闭写端：子进程崩溃时读端才能收到 EOF；同时避免管道写端被无关进程持有。
        send_conn.close()
        running.append((key, proc, recv_conn, time.monotonic()))

    try:
        while idx < len(pending) or running:
            while len(running) < max(1, workers) and idx < len(pending):
                spawn_next()

            progressed = False
            for i, (key, proc, conn, started) in enumerate(list(running)):
                elapsed = time.monotonic() - started
                result = None
                eof = False
                if conn.poll():
                    try:
                        result = conn.recv()
                    except (EOFError, OSError, ValueError):
                        # 子进程未写完就退出/被 kill：按崩溃处理。
                        eof = True
                if result is not None:
                    running.pop(i)
                    conn.close()
                    proc.join(timeout=5)
                    if proc.is_alive():  # pragma: no cover
                        proc.kill()
                        proc.join(timeout=5)
                    status, value = result
                    yield TaskOutcome(
                        key=key,
                        ok=(status == "ok"),
                        value=value if status == "ok" else None,
                        error=None if status == "ok" else str(value),
                        error_kind=None if status == "ok" else "exception",
                        duration_ms=int(elapsed * 1000),
                    )
                    progressed = True
                    break
                if eof or not proc.is_alive():
                    running.pop(i)
                    conn.close()
                    proc.join(timeout=1)
                    if proc.is_alive():  # 管道已关闭却迟迟不退出的异常子进程
                        try:
                            proc.kill()
                        except Exception:  # pragma: no cover
                            pass
                        proc.join(timeout=5)
                    exitcode = proc.exitcode
                    yield TaskOutcome(
                        key=key,
                        ok=False,
                        error=f"worker_crashed exitcode={exitcode}",
                        error_kind="crash",
                        duration_ms=int(elapsed * 1000),
                    )
                    progressed = True
                    break
                if timeout_seconds is not None and elapsed > timeout_seconds:
                    running.pop(i)
                    try:
                        proc.kill()
                    except Exception:  # pragma: no cover
                        pass
                    proc.join(timeout=5)
                    conn.close()
                    yield TaskOutcome(
                        key=key,
                        ok=False,
                        error=f"timeout after {timeout_seconds:.0f}s",
                        error_kind="timeout",
                        duration_ms=int(elapsed * 1000),
                    )
                    progressed = True
                    break
            if not progressed:
                time.sleep(poll_interval)
    finally:
        # 消费者提前中断/关闭生成器时，回收仍在运行的子进程与管道。
        for _, proc, conn, _ in running:
            try:
                proc.kill()
            except Exception:  # pragma: no cover
                pass
            proc.join(timeout=5)
            conn.close()
        running.clear()


def run_serial(
    func: Callable[[Any], Any], items: Iterable[tuple[str, Any]]
) -> Iterator[TaskOutcome]:
    """单进程执行（`--workers 1 --no-subprocess`、调试与测试用）。"""
    for key, payload in items:
        t0 = time.monotonic()
        try:
            value = func(payload)
            yield TaskOutcome(key, True, value, duration_ms=int((time.monotonic() - t0) * 1000))
        except BaseException as exc:  # noqa: BLE001
            yield TaskOutcome(
                key,
                False,
                None,
                error=f"{type(exc).__name__}: {exc}",
                error_kind="exception",
                duration_ms=int((time.monotonic() - t0) * 1000),
            )


def cpu_default_workers() -> int:
    try:
        return max(1, min(4, (os.cpu_count() or 2) // 2))
    except Exception:  # pragma: no cover
        return 2
