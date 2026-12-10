"""P1 排程内核：不可变 Spec / 主循环 / 同刻派发 / 防重入三层 / 装配门面。

对齐 Spec §3.6 与 Go scheduler.go:403-478：可中断等待 → 迟到宽限 5s → runBatch
派发。本模块只提供内核与注入点：不启动线程（P6 才在 prod_server.py 生产模式装配
启动），不写四本账，不碰单写者协议文件，不新增 config 开关，零第三方依赖。

安全说明（门禁误报依据）：E35 把 run() 的阻塞循环判为请求内长任务，但本模块零
HTTP 端点、不在请求路径；202 + 轮询是 HTTP 层语义，与独立线程上的调度循环无关。
"""
from __future__ import annotations

import copy
import logging
import random
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator, Mapping

from .. import config as config_mod
from .jitter import KINDS, next_fire
from .jitter import next_wake as _next_wake

_CST = timezone(timedelta(hours=8))
_LOG = logging.getLogger(__name__)
_WAKE_GRACE_SECONDS = 5.0
_LATE_THRESHOLD_SECONDS = 1.0


@dataclass(frozen=True)
class ScheduleSpec:
    """resolve 后的不可变排程面（Spec §3.7）；任务代码只读此对象。

    random_delay_seed 是调度器实例盐（Go Scheduler.Config.RandomDelaySeed，
    main.go:403 注入），不是 config 键；默认空，禁止打印。
    """

    hours: Mapping[str, tuple[int, ...]]
    enabled: Mapping[str, bool]
    jitter_minutes: int = 0
    jitter_salt: str = ""
    random_delay_minutes: int = 0
    random_delay_seed: str = ""
    activity_report_count: int = 5
    account_delay_min_seconds: int = 0
    account_delay_max_seconds: int = 0
    retry_delay_minutes: int = 0
    retry_max_per_day: int = 1
    ledger_file: str = ""


def resolve(schedule: config_mod.Schedule | None = None) -> ScheduleSpec:
    """一次性 resolve：复制 → normalize（校验错大声失败）→ 冻结；config.py 零改动。"""
    obj = copy.deepcopy(schedule if schedule is not None else config_mod.default_schedule())
    config_mod.normalize(obj)
    return ScheduleSpec(
        hours={kind: tuple(getattr(obj, f"{kind}_hours")) for kind in KINDS},
        enabled={kind: bool(getattr(obj, f"{kind}_enabled")) for kind in KINDS},
        jitter_minutes=obj.jitter_minutes,
        jitter_salt=obj.jitter_salt,
        random_delay_minutes=obj.random_delay_minutes,
        activity_report_count=obj.activity_report_count,
        account_delay_min_seconds=obj.account_delay_min_seconds,
        account_delay_max_seconds=obj.account_delay_max_seconds,
        retry_delay_minutes=obj.retry_delay_minutes,
        retry_max_per_day=obj.retry_max_per_day,
        ledger_file=obj.ledger_file,
    )


class BusyError(RuntimeError):
    """TryLock 失败：Go ErrBusy / admin 409 的 Python 表示。"""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(f"{kind} busy")


class Scheduler:
    """单进程单调度器内核。构造零副作用：不启线程、不读文件、不写文件。"""

    def __init__(self, spec: ScheduleSpec | None = None, *, ledger: Any = None,
                 handlers: Mapping[str, Callable[..., Any]] | None = None,
                 clock: Callable[[], datetime] | None = None,
                 sleep: Callable[[float], bool] | None = None) -> None:
        self.spec = spec if spec is not None else resolve()
        self.ledger = ledger
        self._handlers: dict[str, Callable[..., Any]] = dict(handlers or {})
        self._task_locks = {kind: threading.Lock() for kind in KINDS}
        self._running: set[str] = set()
        self._running_lock = threading.Lock()
        self._marks: dict[tuple[str, str], str] = {}
        self._marks_lock = threading.Lock()
        self.stop_event = threading.Event()
        self._clock = clock or (lambda: datetime.now(_CST))
        self._sleep = sleep or self._default_sleep
        self._scheduled = False

    def _default_sleep(self, seconds: float) -> bool:
        return self.stop_event.wait(seconds)

    def now(self) -> datetime:
        return self._clock()

    # ---- 排程点 ----

    def next_checkin_at(self, now: datetime | None = None) -> datetime | None:
        """Go NextCheckinAt（scheduler.go:666）：复用 nextFire/jitterOffset 同一算法。

        刻意不用 scheduledSlot——Go 此处即如此（random_delay_minutes>0 时实跑走
        fire_at，倒计时与实跑的不对称是 Go 原语义，不在 P1 修补）。禁用返回 None
        （Go 零时间）。
        """
        if not self.spec.enabled.get("checkin", False):
            return None
        moment = now if now is not None else self.now()
        return next_fire(moment, self.spec.hours["checkin"], "checkin",
                         self.spec.jitter_minutes, self.spec.jitter_salt)

    def next_wake(self, now: datetime | None = None) -> tuple[datetime | None, list[str]]:
        moment = now if now is not None else self.now()
        armed = self.ledger.ArmedRetries(moment) if self.ledger is not None else None
        return _next_wake(moment, self.spec, armed)

    # ---- 防重入三层（Spec §3.4）----

    @contextmanager
    def locked(self, kind: str) -> Iterator[None]:
        """任务互斥：acquire(blocking=False) 镜像 Go TryLock，失败即 BusyError。"""
        lock = self._task_locks.get(kind)
        if lock is None or not lock.acquire(blocking=False):
            raise BusyError(kind)
        try:
            yield
        finally:
            lock.release()

    def run_manual(self, kind: str) -> None:
        """手动入口：先挡同任务连点（taskRunning TryLock），再抢任务互斥锁。"""
        if kind not in KINDS:
            raise ValueError(f"unknown task kind: {kind}")
        with self._running_lock:
            if kind in self._running:
                raise BusyError(kind)
            self._running.add(kind)
        try:
            with self.locked(kind):
                self.dispatch(kind, trigger="manual")
        finally:
            with self._running_lock:
                self._running.discard(kind)

    def claim_day(self, family: str, uid: str, now: datetime | None = None) -> bool:
        """当日幂等内存标记（adoptTried/rewardClaimed，uid→CST 日期）：首次 True。

        重启清零、上游幂等兜底（Go 同语义；Spec 坑 5）。
        """
        day = (now if now is not None else self.now()).astimezone(_CST).date().isoformat()
        key = (family, str(uid))
        with self._marks_lock:
            if self._marks.get(key) == day:
                return False
            self._marks[key] = day
            return True

    def claimed_today(self, family: str, uid: str, now: datetime | None = None) -> bool:
        day = (now if now is not None else self.now()).astimezone(_CST).date().isoformat()
        with self._marks_lock:
            return self._marks.get((family, str(uid))) == day

    # ---- 派发与主循环 ----

    def dispatch(self, kind: str, trigger: str = "scheduled") -> None:
        moment = self.now()
        if (trigger == "scheduled" and self.ledger is not None
                and self.ledger.ConsumeRetry(kind, moment)):
            trigger = "retry"  # 手动触发不排不耗重试（Spec §3.3）
        handler = self._handlers.get(kind)
        if handler is None:
            return  # P1 无业务链；P2-P5 注入 handler
        try:
            handler(kind=kind, trigger=trigger, scheduler=self, now=moment)
        except Exception:
            _LOG.exception("scheduler dispatch failed", extra={"kind": kind, "trigger": trigger})
            # 手动触发必须把失败透给调用方（面板 → 500），否则 handler 真失败
            # 仍回 200 accepted = 伪成功（2026-12-10 双角色评审 F1）。
            # scheduled/retry 保持原吞异常语义：后台节拍不被单次失败打断。
            if trigger == "manual":
                raise

    def run_batch(self, kinds: tuple[str, ...] | list[str]) -> None:
        """同刻多 kind 派发（Spec §3.6 顺序执行）；scheduled 标记只在此批内置起。"""
        previous = self._scheduled
        self._scheduled = True
        try:
            for kind in kinds:
                if self.stop_event.is_set():
                    return
                self.dispatch(kind, trigger="scheduled")
        finally:
            self._scheduled = previous

    def await_grace(self, planned: datetime, now: datetime | None = None) -> bool:
        """迟到唤醒网络宽限（scheduler.go:394）：>1s 才等 5s，取消立即放弃本批。"""
        moment = now if now is not None else self.now()
        if (moment - planned).total_seconds() <= _LATE_THRESHOLD_SECONDS:
            return not self.stop_event.is_set()
        _LOG.info("wakeup grace: late catch-up for slot %s", planned.strftime("%H:%M"))
        return not self._sleep(_WAKE_GRACE_SECONDS)

    def run(self) -> None:
        """主循环，阻塞至 stop_event；不新建线程，由调用方决定承载线程（P6）。"""
        while not self.stop_event.is_set():
            at, kinds = self.next_wake()
            if at is None:
                self.stop_event.wait()  # 六类全禁用：不空转，只等退出
                return
            if self.stop_event.wait(max(0.0, (at - self.now()).total_seconds())):
                return
            if not self.await_grace(at):
                return
            self.run_batch(kinds)

    def stop(self) -> None:
        self.stop_event.set()

    def account_gap(self, base_seconds: int, *, scheduled: bool | None = None,
                    rng: Any = None) -> int:
        """L3 账号间随机抖动（random_schedule.go:16）：仅定时批、参数合法时生效。"""
        if scheduled is None:
            scheduled = self._scheduled
        lo = self.spec.account_delay_min_seconds
        hi = self.spec.account_delay_max_seconds
        if not scheduled or hi <= 0 or lo < 0 or hi < lo or hi > 600:
            return base_seconds
        return base_seconds + (rng or random).randint(lo, hi)
