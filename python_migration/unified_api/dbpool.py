"""对应 Go `internal/dbpool` 的整包并列实现（阶段 2 G3a）。

边界声明：本模块是**并列实现 + 对拍证明**，Go 仍是唯一权威运行路径；
不接生产流量、不替换生产 key 池。真随机分支与 wall-clock 仅在注入缺省时
使用系统时钟；对拍一律注入 `oracle.clock.FakeClock` 并开启 `Deterministic`。

逐字对应 `internal/dbpool/pool.go`（436 行 / 17 方法）：

- 10 处 `time.Now()` / `time.Since()` 全部收敛到 ``Clock.now()``（见 `_now`）；
- `sync.Mutex` → `threading.Lock`（非可重入，17 处加锁，私有 *Locked 不再加锁）；
- `Options.Deterministic` 取排序后首个候选，**不是** `random.choice` 假稳定；
- 严格优先级把 0（未设置）视为最低优先级（1<<30），只保留第一档；
- 无优先级且候选 >5 时复刻 Go 的"仅前 5 次选择排序"算法（非全排序）。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Mapping, Protocol

__all__ = ["Key", "Options", "Handle", "Pool", "Stat"]


class Clock(Protocol):
    """被测代码唯一允许读取的时间源（对应 oracle FakeClock 的 now()）。"""

    def now(self) -> datetime: ...


class _SystemClock:
    """缺省时钟；对拍时必须替换为 FakeClock。"""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class RNG(Protocol):
    def int64(self, n: int) -> int: ...


@dataclass
class Key:
    """pool.go:17 —— Priority 小者优先，0=未设置走 idle 策略。"""

    name: str
    key: str
    priority: int = 0


@dataclass
class Options:
    """pool.go:25 —— 时长统一用**秒**（float），与 Go time.Duration 换算见录流器。"""

    rate_limit_cooldown: float = 0.0
    overload_cooldown: float = 0.0
    sticky_ttl: float = 0.0
    large_request_bytes: int = 0
    large_budget: int = 0
    large_window: float = 0.0
    deterministic: bool = False

    def with_defaults(self) -> "Options":
        o = Options(**self.__dict__)
        if o.rate_limit_cooldown <= 0:
            o.rate_limit_cooldown = 60.0
        if o.overload_cooldown <= 0:
            o.overload_cooldown = 15.0
        if o.sticky_ttl <= 0:
            o.sticky_ttl = 600.0
        if o.large_window <= 0:
            o.large_window = 120.0
        return o


@dataclass
class Handle:
    """pool.go:51 —— 单 key 运行态。字段私有化对应 Go 未导出字段。"""

    name: str
    key: str
    priority: int = 0
    cool_until: float = 0.0  # 0 = Go time.Time{} 零值（无冷却）
    last_used: float = 0.0
    fails: int = 0
    disabled: bool = False
    reason: str = ""
    in_flight: int = 0
    large_use: list[float] = field(default_factory=list)

    def Name(self) -> str:
        return self.name

    def Key(self) -> str:
        return self.key


@dataclass
class Stat:
    """pool.go:396 —— CoolLeftMS 仅在冷却中非零（录流器不对其精确值做字节断言）。"""

    name: str
    priority: int = 0
    cooling: bool = False
    cool_left_ms: int = 0
    disabled: bool = False
    reason: str = ""
    fails: int = 0
    in_flight: int = 0

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "priority": self.priority,
            "cooling": self.cooling,
            "cool_left_ms": self.cool_left_ms,
            "disabled": self.disabled,
            "reason": self.reason,
            "fails": self.fails,
            "in_flight": self.in_flight,
        }


@dataclass
class _Sticky:
    name: str
    at: float


class Pool:
    """pool.go:70 —— 所有状态在实例内，公开方法各自持锁。"""

    def __init__(
        self,
        opts: Options | None = None,
        *,
        clock: Clock | None = None,
        rng: RNG | None = None,
    ) -> None:
        self.opt = (opts or Options()).with_defaults()
        self._clock = clock or _SystemClock()
        self._rng = rng
        self._lock = threading.Lock()
        self.items: list[Handle] = []
        self.by_name: dict[str, Handle] = {}
        self.sticky: dict[str, _Sticky] = {}

    # ---- 唯一时间入口（收敛 Go 的 10 处 time.Now / time.Since） ----

    def _now(self) -> float:
        return self._clock.now().timestamp()

    # ---- 增删改查 ----

    def Add(self, k: Key) -> None:
        with self._lock:
            if k.name in self.by_name:
                return
            e = Handle(name=k.name, key=k.key, priority=k.priority)
            self.items.append(e)
            self.by_name[k.name] = e

    def Remove(self, name: str) -> None:
        with self._lock:
            self.by_name.pop(name, None)
            self.items = [e for e in self.items if e.name != name]

    def SetDisabled(self, name: str, disabled: bool) -> bool:
        with self._lock:
            e = self.by_name.get(name)
            if e is None:
                return False
            e.disabled = disabled
            if not disabled:
                e.reason = ""
                e.cool_until = 0.0
            return True

    def Len(self) -> int:
        with self._lock:
            return len(self.items)

    def Key(self, name: str) -> tuple[str, bool]:
        with self._lock:
            e = self.by_name.get(name)
            return (e.key, True) if e is not None else ("", False)

    # ---- 核心选号 ----

    def _budget_full_locked(self, e: Handle, now: float) -> bool:
        """pool.go:242 —— 调用方必须已持锁；本地不重复加锁。"""
        if self.opt.large_budget <= 0 or self.opt.large_window <= 0:
            return False
        kept = [at for at in e.large_use if now - at < self.opt.large_window]
        e.large_use = kept
        return len(kept) >= self.opt.large_budget

    def Pick(self, tried: Mapping[str, bool] | None, large: bool) -> Handle | None:
        with self._lock:
            now = self._now()
            cands: list[tuple[Handle, float]] = []
            for e in self.items:
                if e.disabled or (tried is not None and tried.get(e.name, False)):
                    continue
                if now < e.cool_until:
                    continue
                if large and self._budget_full_locked(e, now):
                    continue
                cands.append((e, now - e.last_used))
            if not cands:
                return None

            sort_method = 0
            for e, _ in cands:
                if e.priority > 0:
                    sort_method = 1
                    break

            if sort_method == 1:
                def key(c: tuple[Handle, float]) -> tuple[int, float]:
                    pr = c[0].priority or (1 << 30)
                    return (pr, -c[1])  # idle 降序

                cands = sorted(cands, key=key)  # Python sort 稳定 == Go SliceStable
                best = cands[0][0].priority
                cut = 0
                for e, _ in cands:
                    if e.priority != best:
                        break
                    cut += 1
                cands = cands[:cut]
            elif len(cands) > 5:
                # pool.go:216-223：仅对前 5 个位置做选择排序，不是全排序。
                for i in range(5):
                    for j in range(i + 1, len(cands)):
                        if cands[j][1] > cands[i][1]:
                            cands[i], cands[j] = cands[j], cands[i]
                cands = cands[:5]

            if self.opt.deterministic:
                chosen = cands[0][0]
            else:
                if self._rng is None:
                    raise RuntimeError("非 Deterministic 模式必须注入 RNG（对拍禁止隐式随机）")
                chosen = cands[self._rng.int64(len(cands))][0]
            chosen.last_used = now
            return chosen

    # ---- 状态更新 ----

    def NoteLarge(self, name: str) -> None:
        with self._lock:
            e = self.by_name.get(name)
            if e is not None:
                e.large_use.append(self._now())

    def NoteSuccess(self, name: str) -> None:
        with self._lock:
            e = self.by_name.get(name)
            if e is not None:
                e.fails = 0

    def NoteRateLimit(self, name: str, retry_after: float) -> None:
        with self._lock:
            e = self.by_name.get(name)
            if e is None:
                return
            e.fails += 1
            d = self.opt.rate_limit_cooldown
            if retry_after > d:
                d = retry_after
            e.cool_until = self._now() + d

    def NoteOverload(self, name: str) -> None:
        with self._lock:
            e = self.by_name.get(name)
            if e is None:
                return
            e.fails += 1
            e.cool_until = self._now() + self.opt.overload_cooldown

    def NoteAuthFailure(self, name: str, reason: str) -> None:
        with self._lock:
            e = self.by_name.get(name)
            if e is not None:
                e.disabled = True
                e.reason = reason

    # ---- 会话粘性 ----

    def ResolveSticky(self, conv: str) -> tuple[str, bool]:
        if conv == "":
            return "", False
        with self._lock:
            s = self.sticky.get(conv)
            if s is None or self._now() - s.at > self.opt.sticky_ttl:
                self.sticky.pop(conv, None)
                return "", False
            e = self.by_name.get(s.name)
            if e is not None and e.disabled:
                self.sticky.pop(conv, None)
                return "", False
            return s.name, True

    def BindSticky(self, conv: str, name: str) -> None:
        if conv == "" or name == "":
            return
        with self._lock:
            self.sticky[conv] = _Sticky(name=name, at=self._now())

    def UnbindSticky(self, conv: str) -> None:
        with self._lock:
            self.sticky.pop(conv, None)

    def PickBySticky(self, name: str, large: bool) -> Handle | None:
        with self._lock:
            e = self.by_name.get(name)
            if e is None or e.disabled:
                return None
            now = self._now()
            if now < e.cool_until:
                return None
            if large and self._budget_full_locked(e, now):
                return None
            e.last_used = now
            return e

    def SetPriorityOrder(self, names: list[str]) -> tuple[bool, list[str] | None]:
        with self._lock:
            if len(names) != len(self.by_name):
                return False, None
            seen: set[str] = set()
            for n in names:
                if n == "" or n in seen or n not in self.by_name:
                    return False, None
                seen.add(n)
            for i, n in enumerate(names):
                self.by_name[n].priority = i + 1
            return True, list(names)

    # ---- 观测 ----

    def Stats(self) -> list[Stat]:
        with self._lock:
            now = self._now()
            out: list[Stat] = []
            for e in self.items:
                s = Stat(name=e.name, priority=e.priority, disabled=e.disabled,
                         reason=e.reason, fails=e.fails, in_flight=e.in_flight)
                if now < e.cool_until:
                    s.cooling = True
                    s.cool_left_ms = int((e.cool_until - now) * 1000.0)
                out.append(s)
            return out

    def Healthy(self) -> int:
        with self._lock:
            now = self._now()
            return sum(1 for e in self.items if not e.disabled and not now < e.cool_until)
