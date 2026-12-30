"""并行执行器测试：独立进程、超时、崩溃隔离、大消息与无信号量通信。"""

from __future__ import annotations

import os
import time

from ebkit.infra.parallel import run_parallel


def _pid_and_double(value: int):
    return os.getpid(), value * 2


def _fail_if_negative(value: int) -> int:
    if value < 0:
        raise ValueError(f"bad value: {value}")
    return value * 10


def _crash_if_negative(value: int) -> int:
    if value < 0:
        os._exit(7)
    return value * 10


def _sleep_then_return(payload):
    delay, value = payload
    time.sleep(delay)
    return value


def _large_bytes(size: int) -> bytes:
    return b"x" * size


def _unpicklable(value: int):
    return lambda: value


def test_results_come_from_separate_worker_processes():
    outcomes = list(
        run_parallel(_pid_and_double, [("a", 1), ("b", 2)], workers=2, timeout_seconds=30)
    )
    by_key = {o.key: o for o in outcomes}
    assert set(by_key) == {"a", "b"}
    assert by_key["a"].ok and by_key["a"].value[1] == 2
    assert by_key["b"].ok and by_key["b"].value[1] == 4
    # 每个任务都在独立子进程中执行，而不是复用父进程或线程。
    assert by_key["a"].value[0] != os.getpid()
    assert by_key["b"].value[0] != os.getpid()
    assert by_key["a"].error is None and by_key["a"].error_kind is None


def test_exception_is_isolated_and_reported_as_exception():
    outcomes = list(
        run_parallel(
            _fail_if_negative,
            [("bad", -1), ("good", 2)],
            workers=2,
            timeout_seconds=30,
        )
    )
    by_key = {o.key: o for o in outcomes}
    assert not by_key["bad"].ok
    assert by_key["bad"].value is None
    assert by_key["bad"].error_kind == "exception"
    assert by_key["bad"].error == "ValueError: bad value: -1"
    assert by_key["good"].ok
    assert by_key["good"].value == 20


def test_crash_is_isolated_and_reported_as_crash():
    outcomes = list(
        run_parallel(
            _crash_if_negative,
            [("crashed", -1), ("good", 2)],
            workers=2,
            timeout_seconds=30,
        )
    )
    by_key = {o.key: o for o in outcomes}
    assert not by_key["crashed"].ok
    assert by_key["crashed"].error_kind == "crash"
    assert by_key["crashed"].error == "worker_crashed exitcode=7"
    assert by_key["good"].ok
    assert by_key["good"].value == 20


def test_timeout_kills_stuck_worker_and_batch_continues():
    started = time.monotonic()
    outcomes = list(
        run_parallel(
            _sleep_then_return,
            [("stuck", (10.0, "late")), ("fast", (0.0, "ok")), ("after", (0.0, "done"))],
            workers=2,
            timeout_seconds=0.5,
        )
    )
    elapsed = time.monotonic() - started
    by_key = {o.key: o for o in outcomes}
    assert set(by_key) == {"stuck", "fast", "after"}
    assert by_key["fast"].ok and by_key["fast"].value == "ok"
    assert by_key["after"].ok and by_key["after"].value == "done"
    assert not by_key["stuck"].ok
    assert by_key["stuck"].error_kind == "timeout"
    assert by_key["stuck"].error.startswith("timeout after ")
    # 超时后必须立即回收子进程，而不是等任务自己睡醒。
    assert elapsed < 8.0


def test_unpicklable_result_is_reported_as_exception_not_crash_or_timeout():
    outcomes = list(run_parallel(_unpicklable, [("x", 1)], timeout_seconds=10))
    outcome = outcomes[0]
    assert not outcome.ok
    assert outcome.error_kind == "exception"
    assert outcome.value is None
    # CPython versions use both "Can't pickle" and "Can't get local object".
    # Verify the offending return value rather than the interpreter's wording.
    assert "_unpicklable.<locals>.<lambda>" in outcome.error


def test_large_results_do_not_block_or_deadlock():
    size = 4 * 1024 * 1024
    started = time.monotonic()
    outcomes = list(
        run_parallel(
            _large_bytes,
            [("a", size), ("b", size), ("c", size)],
            workers=2,
            timeout_seconds=10,
        )
    )
    elapsed = time.monotonic() - started
    assert {o.key for o in outcomes} == {"a", "b", "c"}
    assert all(o.ok and len(o.value) == size for o in outcomes)
    # 大结果必须边写边读，不能等子进程退出后才读管道而互相阻塞。
    assert elapsed < 10.0


def test_parallel_does_not_create_semaphore_backed_queue(monkeypatch):
    import multiprocessing.context as mp_context

    def _forbidden(*args, **kwargs):
        raise AssertionError("multiprocessing.Queue requires SemLock")

    monkeypatch.setattr(mp_context.BaseContext, "Queue", _forbidden)
    outcomes = list(run_parallel(_pid_and_double, [("a", 1)], workers=1, timeout_seconds=30))
    assert outcomes[0].ok and outcomes[0].value[1] == 2
