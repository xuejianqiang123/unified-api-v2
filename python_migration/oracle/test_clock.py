"""FakeClock 真实单测：可推进、可重放、无真实 sleep。"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from clock import FakeClock

START = datetime(2026, 9, 25, 0, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbid(*args: object, **kwargs: object) -> None:
        pytest.fail("FakeClock 单测中禁止调用真实 time.sleep")

    monkeypatch.setattr(time, "sleep", forbid)


def run_in_thread(fn):  # type: ignore[no-untyped-def]
    """启动一个守护线程执行 fn，返回 (thread, 结果字典)。"""
    box: dict[str, object] = {}

    def worker() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # pragma: no cover - 仅在异常时触发
            box["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    return thread, box


def test_now_is_deterministic_and_advance_drives_it() -> None:
    clock = FakeClock(START)
    assert clock.now() == START
    assert clock.monotonic() == 0.0

    assert clock.advance(30) == 0
    assert clock.now() == START + timedelta(seconds=30)
    assert clock.monotonic() == 30.0

    with pytest.raises(ValueError):
        clock.advance(-1)


def test_sleep_wakes_only_on_advance_and_never_calls_time_sleep() -> None:
    clock = FakeClock(START)
    thread, box = run_in_thread(lambda: clock.sleep(10))
    thread.join(0.2)  # 仅让线程完成注册，不是被测代码的真实等待

    assert clock.pending_waits == 1
    assert "value" not in box
    assert clock.advance(9) == 0
    assert "value" not in box
    assert clock.advance(1) == 1

    thread.join(2)
    assert "error" not in box
    assert box["value"] is None
    assert clock.sleep_calls == [10.0]
    assert clock.now() == START + timedelta(seconds=10)


def test_wait_until_absolute_target() -> None:
    clock = FakeClock(START)
    target = START + timedelta(seconds=3)
    thread, box = run_in_thread(lambda: clock.wait_until(target))
    thread.join(0.2)

    assert clock.pending_waits == 1
    assert clock.advance(2) == 0
    assert clock.advance(1) == 1
    thread.join(2)

    assert "error" not in box
    assert box["value"] is True
    assert clock.now() == target


def test_cancellable_wait_returns_false_without_advancing() -> None:
    clock = FakeClock(START)
    token = clock.new_cancellation()

    assert clock.wait(0, token) is True  # 零等待立即返回成功
    thread, box = run_in_thread(lambda: clock.wait(30, token))
    thread.join(0.2)
    assert clock.pending_waits == 1

    token.cancel()
    thread.join(2)
    assert "error" not in box
    assert box["value"] is False
    assert clock.pending_waits == 0
    assert clock.now() == START  # 取消不推进虚拟时间

    clock.advance(30)
    assert clock.wait_calls == [0.0, 30.0]
    token.cancel()
    assert clock.wait(1, token) is False  # 已取消的令牌立即拒绝


def test_await_grace_zero_delay_vs_late_catch_up() -> None:
    clock = FakeClock(START)
    token = clock.new_cancellation()

    assert clock.await_grace(START, 5, token) is True
    clock.advance(0.5)
    assert clock.await_grace(START, 5, token) is True
    assert clock.wait_calls == []  # 准点与阈值内抖动都不等待

    clock.advance(29.5)  # now = START + 30s，超过 1s 迟到阈值
    thread, box = run_in_thread(lambda: clock.await_grace(START, 5, token))
    thread.join(0.2)
    assert clock.pending_waits == 1
    assert clock.advance(4) == 0
    assert clock.advance(1) == 1
    thread.join(2)

    assert "error" not in box
    assert box["value"] is True
    assert clock.wait_calls == [5.0]


def test_await_grace_cancellation_interrupts_wait() -> None:
    clock = FakeClock(START)
    clock.advance(30)
    token = clock.new_cancellation()

    thread, box = run_in_thread(lambda: clock.await_grace(START, 5, token))
    thread.join(0.2)
    assert clock.pending_waits == 1

    token.cancel()
    thread.join(2)
    assert "error" not in box
    assert box["value"] is False
    assert clock.wait_calls == [5.0]
    assert clock.now() == START + timedelta(seconds=30)
