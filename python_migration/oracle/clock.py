"""时钟源：FakeClock（测试面确定性虚拟时钟）与 SystemClock（生产面真实时钟）。

设计约束：
- FakeClock 内部不调用 ``time.sleep``，也不做任何带 timeout 的真实等待；
  时间只在 ``advance()`` 被调用时前进。
- ``now()`` 返回带时区的 ``datetime``，``monotonic()`` 返回经过秒数。
- ``sleep()`` 是可被 ``advance()`` 唤醒的阻塞等待（供被测代码在线程中调用）；
  ``wait()`` / ``wait_until()`` 额外支持 ``Cancellation`` 取消，
  对应 scheduler 的 ``awaitWakeupGrace(ctx, planned)``。
- SystemClock 是真实时钟（墙钟 + 单调钟），生产装配专用。G1 纪律：FakeClock
  只留测试面——生产 Pool/QuotaClient 装配一律走 SystemClock，否则冷却判据
  （``now < cool_until``）被冻结时钟钉死为永假、落盘时间戳被污染。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Union

TimePoint = Union[datetime, float, int]

__all__ = ["Cancellation", "FakeClock", "SystemClock"]


class Cancellation:
    """可取消令牌，对应 Go 的 ``context.Context``。

    只能由 ``FakeClock.new_cancellation()`` 创建；``cancel()`` 会唤醒所有
    正在等待的线程，使它们以 ``False`` 返回，而不需要真实时间推进。
    """

    def __init__(self, clock: FakeClock) -> None:
        self._clock = clock
        self._cancelled = False

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def cancel(self) -> None:
        with self._clock._cv:
            if not self._cancelled:
                self._cancelled = True
                self._clock._cv.notify_all()


class _Waiter:
    def __init__(self, deadline: float, cancellation: Cancellation | None) -> None:
        self.deadline = deadline
        self.cancellation = cancellation
        self.done = False
        self.woke = False  # True=等到时刻；False=被取消


class FakeClock:
    """虚拟时钟：now / advance / sleep / 可取消等待，全部由测试驱动。"""

    def __init__(
        self,
        start: datetime | None = None,
        *,
        tz: timezone = timezone.utc,
    ) -> None:
        self._tz = tz
        self._start = start or datetime(2026, 1, 1, tzinfo=tz)
        if self._start.tzinfo is None:
            self._start = self._start.replace(tzinfo=tz)
        self._elapsed = 0.0
        self._cv = threading.Condition()  # 内部使用可重入锁
        self._waiters: list[_Waiter] = []
        self.sleep_calls: list[float] = []
        self.wait_calls: list[float] = []

    # ---- 读时间 ----

    def now(self) -> datetime:
        with self._cv:
            return self._start + timedelta(seconds=self._elapsed)

    def monotonic(self) -> float:
        """虚拟经过秒数，用于断言迟到量/耗时而不读真实时间。"""
        with self._cv:
            return self._elapsed

    @property
    def pending_waits(self) -> int:
        with self._cv:
            return len(self._waiters)

    # ---- 推进时间 ----

    def advance(self, seconds: float) -> int:
        """推进虚拟时间，返回本次到点被唤醒的等待者数量。"""
        if seconds < 0:
            raise ValueError("虚拟时间不能倒退")
        with self._cv:
            self._elapsed += float(seconds)
            woken = 0
            for waiter in self._waiters:
                if not waiter.done and waiter.deadline <= self._elapsed:
                    waiter.done = True
                    waiter.woke = True
                    woken += 1
            self._cv.notify_all()
            return woken

    # ---- 等待 ----

    def sleep(self, seconds: float) -> None:
        """阻塞直到虚拟时间推进 ``seconds``；不会调用真实 sleep。"""
        if seconds < 0:
            raise ValueError("sleep 秒数不能为负")
        with self._cv:
            self.sleep_calls.append(float(seconds))
            deadline = self._elapsed + float(seconds)
            if deadline <= self._elapsed:
                return
            waiter = _Waiter(deadline, None)
            self._waiters.append(waiter)
            try:
                while not waiter.done:
                    self._cv.wait()
            finally:
                self._waiters.remove(waiter)

    def new_cancellation(self) -> Cancellation:
        return Cancellation(self)

    def wait(
        self,
        seconds: float,
        cancellation: Cancellation | None = None,
    ) -> bool:
        """等待 ``seconds`` 虚拟秒；到点返回 True，被取消返回 False。"""
        if seconds < 0:
            raise ValueError("wait 秒数不能为负")
        with self._cv:
            self.wait_calls.append(float(seconds))
            if cancellation is not None and cancellation.cancelled:
                return False
            deadline = self._elapsed + float(seconds)
            if deadline <= self._elapsed:
                return True
            waiter = _Waiter(deadline, cancellation)
            self._waiters.append(waiter)
            try:
                while not waiter.done:
                    if cancellation is not None and cancellation.cancelled:
                        waiter.done = True
                        waiter.woke = False
                        break
                    self._cv.wait()
            finally:
                self._waiters.remove(waiter)
            return waiter.woke

    def wait_until(
        self,
        target: TimePoint,
        cancellation: Cancellation | None = None,
    ) -> bool:
        """等到绝对虚拟时刻 ``target``（datetime 或相对起点的秒数）。"""
        with self._cv:
            if isinstance(target, datetime):
                point = target if target.tzinfo else target.replace(tzinfo=self._tz)
                deadline = (point - self._start).total_seconds()
            else:
                deadline = float(target)
            remaining = deadline - self._elapsed
        return self.wait(max(0.0, remaining), cancellation)

    def await_grace(
        self,
        planned: TimePoint,
        grace_seconds: float,
        cancellation: Cancellation | None = None,
        *,
        late_threshold: float = 1.0,
    ) -> bool:
        """对应 ``awaitWakeupGrace``：迟到超过阈值才等满宽限，取消返回 False。"""
        with self._cv:
            if isinstance(planned, datetime):
                point = planned if planned.tzinfo else planned.replace(tzinfo=self._tz)
                planned_seconds = (point - self._start).total_seconds()
            else:
                planned_seconds = float(planned)
            late = self._elapsed - planned_seconds
        if late <= late_threshold:
            return cancellation is None or not cancellation.cancelled
        return self.wait(grace_seconds, cancellation)


class SystemClock:
    """真实时钟。生产装配专用；测试一律注入 FakeClock。

    G1 纪律：FakeClock 只留测试面。生产 Pool / QuotaClient 装配一律走
    SystemClock——否则冷却判据（``now < cool_until``）被冻结时钟钉死为永假、
    落盘时间戳被污染（冻结钟把 2026-01-01 起点写进 state/relay 档案）。
    """

    def now(self) -> datetime:
        """当前 UTC 时刻（tz-aware，与 FakeClock.now() 约定一致）。"""
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        """单调时钟经过秒数（不受墙钟调整影响，供超时/间隔测量）。"""
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        """阻塞等待真实时间流逝。生产面极少用到；保留接口对称。"""
        time.sleep(seconds)
