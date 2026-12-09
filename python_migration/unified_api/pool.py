"""阶段 3 S2：Go ``internal/pool``（12 文件 / 3,323 行，WorkBuddy 号池，≠ dbpool）
整包 Python 等价实现。

边界：并列实现 + golden 对拍，不接生产流量。

完整迁移：transition 状态机原语（clearCooling/disable/reviveCooling/
setManualDisabled）、state/entry/cooldown/pick/degrade/realm/persist/watch；
24+ 处 time.Now 统一 ``self.clock.now()``；`minPickGap` 改实例属性；PCG 洗牌用
FakeRNG 替身（golden 比 calls 序列）；`int64(w*1e6+0.5)` 用 ``int(x+0.5)``；
inFlight atomic.Int64 用 ``dict[uid,int] + threading.Lock`` 复刻 CAS；后台 flush /
watch 用显式 tick 调度，不启真线程。
"""
from __future__ import annotations

import copy
import math
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from python_migration.oracle.clock import FakeClock, SystemClock
from python_migration.oracle.rng import FakeRNG
from python_migration.unified_api import auth, gojson, logfmt
from python_migration.unified_api.relay import ZERO_TIME, _as_dt, _go_time
from python_migration.unified_api.testkit import FakeFS

__all__ = [
    "COOL_HARD", "COOL_SOFT", "ZERO", "PoolError", "Entry", "Pool",
    "DEFAULT_MIN_PICK_GAP", "next_day_4am", "SESSION_DEAD_THRESHOLD",
]

COOL_HARD, COOL_SOFT = 0, 1
ZERO = datetime(1, 1, 1, tzinfo=timezone.utc)
DEFAULT_MIN_PICK_GAP = 0.1
SESSION_DEAD_THRESHOLD = 3
DEFAULT_BREAKER_THRESHOLD = 3
DEFAULT_BREAKER_COOLDOWN = 1800.0
DEFAULT_BREAKER_COOLDOWN_MAX = 6 * 3600.0
DEFAULT_SOFT_RATE_MAX = 2 * 3600.0
DEFAULT_DEGRADE_THRESHOLD = 5
DEFAULT_DEGRADE_COOLDOWN = 600.0
DEFAULT_DEGRADE_COOLDOWN_MAX = 2 * 3600.0
MODEL_COST_TTL = 6 * 3600.0
MODEL_BLOCK_BASE_TTL = 6 * 3600.0
MODEL_BLOCK_MAX_TTL = 24 * 3600.0
MODEL_BLOCK_SHIFT = 6
DEGRADE_REASON = "consecutive failures"
SESSION_DEAD_REASON = "12153 session dead"


class PoolError(RuntimeError):
    pass


class ScriptedRNG:
    """按预设序列返回 int64(n) 的注入替身（golden 比 calls 序列）。"""

    def __init__(self, sequence: list[int] | None = None) -> None:
        self.sequence = list(sequence or [])
        self.calls: list[dict[str, Any]] = []
        self._i = 0

    def int64(self, n: int) -> int:
        if self._i >= len(self.sequence):
            v = 0
        else:
            v = self.sequence[self._i] % max(n, 1)
        self._i += 1
        self.calls.append({"method": "int64", "n": n, "result": v})
        return v

    def reset(self) -> None:
        self._i = 0
        self.calls.clear()


def next_day_4am(now: datetime) -> datetime:
    if now.hour < 4:
        return now.replace(hour=4, minute=0, second=0, microsecond=0)
    return (now + timedelta(days=1)).replace(hour=4, minute=0, second=0, microsecond=0)


def _cool_kind_str(kind: int) -> str:
    return {COOL_HARD: "hard_credit", COOL_SOFT: "soft_rate"}.get(kind, "unknown")


@dataclass
class Entry:
    uid: str
    realm: str = "cn"
    groups: list[str] = field(default_factory=list)
    nickname: str = ""
    expires_at: int = 0
    credits: int = 0
    credits_expiring: int = 0
    priority: int = 0
    success_count: int = 0
    err_total: int = 0
    last_err: datetime = ZERO
    last_success: datetime = ZERO
    cool_kind: int = COOL_HARD
    until: datetime = ZERO
    disabled: bool = False
    reason: str = ""
    manual_disabled: bool = False
    manual_reason: str = ""
    last_used: datetime = ZERO
    used_seq: int = 0
    breaker_until: datetime = ZERO
    fails: int = 0
    retry_count: int = 0
    soft_streak: int = 0
    model_cooldowns: dict[str, dict[str, Any]] = field(default_factory=dict)
    session_dead_fails: int = 0
    refresh_ok_at: datetime = ZERO
    refresh_fail_streak: int = 0
    last_refresh_err: str = ""
    consecutive_fails: int = 0
    degrade_until: datetime = ZERO
    model_cost: dict[str, dict[str, Any]] = field(default_factory=dict)

    # ---- transition 原语（单一权威）----
    def clear_cooling(self) -> None:
        self.until = ZERO
        self.cool_kind = COOL_HARD
        self.reason = ""
        self.soft_streak = 0
        self.model_cooldowns = {}

    def disable(self, reason: str) -> None:
        self.clear_cooling()
        self.disabled = True
        self.reason = reason

    def revive_cooling(self, credits: int) -> None:
        self.credits = credits
        self.clear_cooling()

    def set_manual_disabled(self, disabled: bool, reason: str) -> None:
        self.manual_disabled = disabled
        self.manual_reason = reason if disabled else ""

    # ---- 健康判定 ----
    def healthy(self, now: datetime) -> bool:
        if self.disabled or self.manual_disabled:
            return False
        if self.until != ZERO and now < self.until:
            return False
        if self.breaker_until != ZERO and now < self.breaker_until:
            return False
        if self.degrade_until != ZERO and now < self.degrade_until:
            return False
        return True

    def model_exempt(self) -> bool:
        return bool(self.model_cooldowns) and not self.disabled and not self.manual_disabled and self.breaker_until == ZERO

    def model_cooled(self, now: datetime, model: str) -> bool:
        if not model or model not in self.model_cooldowns:
            return False
        mc = self.model_cooldowns[model]
        return mc["until"] != ZERO and now < mc["until"]

    def healthy_for_model(self, now: datetime, model: str) -> bool:
        return self.healthy(now) and not self.model_cooled(now, model)

    def model_cost_of(self, model: str, now: datetime) -> tuple[dict[str, Any], bool]:
        if not model or model not in self.model_cost:
            return {}, False
        mc = self.model_cost[model]
        if mc["last_seen"] == ZERO or now - mc["last_seen"] > timedelta(seconds=MODEL_COST_TTL):
            return {}, False
        return mc, True

    def prune_expired(self, now: datetime) -> None:
        self.model_cooldowns = {m: c for m, c in self.model_cooldowns.items()
                                if c["until"] != ZERO and now < c["until"]}
        self.model_cost = {m: c for m, c in self.model_cost.items()
                           if c["last_seen"] != ZERO and now - c["last_seen"] <= timedelta(seconds=MODEL_COST_TTL)}

    def expiry(self, now: datetime) -> datetime:
        t = ZERO
        for cand in (self.until, self.breaker_until, self.degrade_until):
            if cand != ZERO and now < cand and (t == ZERO or cand < t):
                t = cand
        return t

    def fallback_kind(self, now: datetime) -> str:
        if self.breaker_until != ZERO and now < self.breaker_until:
            if self.until == ZERO or now >= self.until or self.breaker_until < self.until:
                return "breaker"
        return "soft"


class Pool:
    def __init__(
        self,
        state_fp: str = "",
        *,
        clock: FakeClock | SystemClock | None = None,
        fs: FakeFS | None = None,
        rng: FakeRNG | None = None,
        min_pick_gap: float = DEFAULT_MIN_PICK_GAP,
    ) -> None:
        self.clock = clock or SystemClock()  # G1：缺省真实钟，冻结钟只留测试面
        self.fs = fs or FakeFS(self.clock)
        self.rng = rng or FakeRNG(0)
        self.state_fp = state_fp
        self.min_pick_gap = min_pick_gap  # 包级全局 → 实例属性
        self.by_uid: dict[str, Entry] = {}
        self.dirty = False
        self._lock = threading.RLock()
        self._inflight: dict[str, int] = {}  # atomic.Int64 的 dict+Lock 复刻
        self.breaker_threshold = DEFAULT_BREAKER_THRESHOLD
        self.breaker_cooldown = DEFAULT_BREAKER_COOLDOWN
        self.breaker_max = DEFAULT_BREAKER_COOLDOWN_MAX
        self.soft_rate_max = DEFAULT_SOFT_RATE_MAX
        self.credit_exhausted = 0.0
        self.degrade_threshold = DEFAULT_DEGRADE_THRESHOLD
        self.degrade_cooldown = DEFAULT_DEGRADE_COOLDOWN
        self.degrade_max = DEFAULT_DEGRADE_COOLDOWN_MAX
        self.idle_weight_per_hour = 0.5
        self.idle_weight_max = 5.0
        self.priority_mode = False
        self.max_in_flight = 0
        self.max_in_flight_global = 0
        self.pick_seq = 0
        self.cost_explore_interval = 1800.0
        self.explore_last: dict[str, datetime] = {}
        self.cost_explore_events = 0
        self._watch_base: str | None = None
        self._watch_dir = ""
        if state_fp:
            self.load()

    @property
    def rand_calls(self) -> list[dict]:
        return self.rng.calls

    def _now(self) -> datetime:
        return self.clock.now()

    # ---- 配置注入 ----
    def set_breaker(self, threshold: int, cooldown: float, cooldown_max: float) -> None:
        with self._lock:
            if threshold > 0:
                self.breaker_threshold = threshold
            if cooldown > 0:
                self.breaker_cooldown = cooldown
            if cooldown_max > 0:
                self.breaker_max = cooldown_max

    def set_soft_rate_max(self, d: float) -> None:
        with self._lock:
            if d > 0:
                self.soft_rate_max = d

    def set_credit_exhausted(self, d: float) -> None:
        with self._lock:
            self.credit_exhausted = d

    def set_degrade(self, threshold: int, cooldown: float, cooldown_max: float) -> None:
        with self._lock:
            if threshold > 0:
                self.degrade_threshold = threshold
            if cooldown > 0:
                self.degrade_cooldown = cooldown
            if cooldown_max > 0:
                self.degrade_max = cooldown_max

    def set_selection_mode(self, mode: str) -> None:
        with self._lock:
            self.priority_mode = mode.strip().lower() == "priority"

    def selection_mode(self) -> str:
        return "priority" if self.priority_mode else "weighted"

    def set_priority_order(self, uids: list[str]) -> tuple[bool, list[str] | None]:
        """对应 Go SetPriorityOrder：全量且无重复/空 uid 才写入 priority=i+1。"""
        with self._lock:
            if len(uids) != len(self.by_uid):
                return False, None
            seen: set[str] = set()
            for uid in uids:
                if not uid or uid in seen or uid not in self.by_uid:
                    return False, None
                seen.add(uid)
            for i, uid in enumerate(uids):
                self.by_uid[uid].priority = i + 1
            self.dirty = True
            return True, list(uids)

    def set_weights(self, idle_per_hour: float, idle_max: float) -> None:
        with self._lock:
            if idle_per_hour > 0:
                self.idle_weight_per_hour = idle_per_hour
            if idle_max > 0:
                self.idle_weight_max = idle_max

    def set_max_in_flight(self, n: int) -> None:
        with self._lock:
            if n >= 0:
                self.max_in_flight = n

    def set_max_in_flight_global(self, n: int) -> None:
        with self._lock:
            if n >= 0:
                self.max_in_flight_global = n

    def set_cost_explore_interval(self, d: float) -> None:
        with self._lock:
            if d >= 0:
                self.cost_explore_interval = d

    # ---- 容器 ----
    def add(self, uid: str, realm: str = "cn", groups: list[str] | None = None,
            nickname: str = "", expires_at: int = 0) -> None:
        with self._lock:
            if uid in self.by_uid:
                e = self.by_uid[uid]
                e.realm, e.groups, e.nickname, e.expires_at = realm, list(groups or []), nickname, expires_at
                return
            self.by_uid[uid] = Entry(uid, realm=realm, groups=list(groups or []),
                                     nickname=nickname, expires_at=expires_at)

    def sync_to_dir(self, auths: list[dict[str, Any]]) -> None:
        with self._lock:
            seen = set()
            for a in auths:
                uid = a["uid"]
                seen.add(uid)
                self.add(uid, a.get("realm", "cn"), a.get("groups"), a.get("nickname", ""),
                         int(a.get("expires_at", 0) or 0))
            removed = [u for u in self.by_uid if u not in seen]
            for u in removed:
                del self.by_uid[u]
                self._inflight.pop(u, None)
            if removed:
                # Go SyncToDir：剔除结果 saveLocked **无条件**持久化（「避免已删账号
                # 在下次启动时被 load() 复活」）——forced=True 对齐（dirty 哨兵在
                # 纯剔除路径不置位，非 forced 会静默跳过）。
                self.save(forced=True)

    def remove(self, uid: str) -> bool:
        with self._lock:
            if uid not in self.by_uid:
                return False
            del self.by_uid[uid]
            self._inflight.pop(uid, None)
            self.save()
            return True

    # ---- 在途 CAS ----
    def _limit(self, e: Entry) -> int:
        if self.max_in_flight_global > 0 and e.realm == "global":
            return self.max_in_flight_global
        return self.max_in_flight

    def acquire(self, uid: str) -> bool:
        with self._lock:
            e = self.by_uid.get(uid)
            if e is None:
                return False
            limit = self._limit(e)
            cur = self._inflight.get(uid, 0)
            if limit <= 0:
                self._inflight[uid] = cur + 1
                return True
            if cur >= limit:
                return False
            self._inflight[uid] = cur + 1
            return True

    def release(self, uid: str) -> None:
        with self._lock:
            cur = self._inflight.get(uid, 0)
            if cur > 0:
                self._inflight[uid] = cur - 1

    def in_flight_full(self, uid: str) -> bool:
        limit = self._limit(self.by_uid[uid])
        return limit > 0 and self._inflight.get(uid, 0) >= limit

    # ---- 状态演进 ----
    def disable(self, uid: str, reason: str) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if e:
                e.disable(reason)
                self.dirty = True

    def note_session_dead(self, uid: str) -> bool:
        with self._lock:
            e = self.by_uid.get(uid)
            if not e:
                return False
            e.session_dead_fails += 1
            if e.session_dead_fails < SESSION_DEAD_THRESHOLD:
                self.dirty = True
                return False
            e.session_dead_fails = 0
            e.disable(SESSION_DEAD_REASON)
            return True

    def clear_session_dead(self, uid: str) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if e and e.session_dead_fails:
                e.session_dead_fails = 0
                self.dirty = True

    def note_refresh_ok(self, uid: str) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if e:
                e.refresh_ok_at = self._now()
                e.refresh_fail_streak = 0
                e.last_refresh_err = ""

    def note_refresh_fail(self, uid: str, err: str) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if e:
                e.refresh_fail_streak += 1
                e.last_refresh_err = logfmt.truncate(err, 80)

    def revive_disabled(self, uid: str) -> bool:
        with self._lock:
            e = self.by_uid.get(uid)
            if not e or not e.disabled:
                return False
            e.disabled, e.reason, e.session_dead_fails = False, "", 0
            self.dirty = True
            return True

    def set_manual_disabled(self, uid: str, disabled: bool, reason: str) -> tuple[bool, bool]:
        with self._lock:
            e = self.by_uid.get(uid)
            if not e:
                return False, False
            if e.manual_disabled == disabled and (not disabled or e.manual_reason == reason):
                return True, False
            e.set_manual_disabled(disabled, reason)
            self.dirty = True
            return True, True

    def manual_disabled_state(self, uid: str) -> tuple[bool, str, bool]:
        e = self.by_uid.get(uid)
        return (e.manual_disabled, e.manual_reason, True) if e else (False, "", False)

    def reenable_if_credits(self, uid: str, remain: int) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if e:
                if remain > 0 and not e.disabled:
                    e.revive_cooling(remain)
                else:
                    e.credits = remain
                self.dirty = True

    def set_credits(self, uid: str, credits: int) -> None:
        with self._lock:
            if uid in self.by_uid:
                self.by_uid[uid].credits = credits
                self.dirty = True

    def set_credits_detailed(self, uid: str, credits: int, expiring: int) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if e:
                expiring = min(max(expiring, 0), credits)
                e.credits, e.credits_expiring = credits, expiring
                self.dirty = True

    def note_error(self, uid: str) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if e:
                e.err_total += 1
                e.last_err = self._now()
                self._record_breaker_failure(e)
                self.dirty = True

    def _record_breaker_failure(self, e: Entry) -> None:
        e.fails += 1
        if e.fails < self.breaker_threshold:
            return
        d = self.breaker_cooldown
        for _ in range(e.retry_count):
            d *= 2
            if d >= self.breaker_max:
                d = self.breaker_max
                break
        e.fails = 0
        e.retry_count += 1
        e.breaker_until = self._now() + timedelta(seconds=d)

    def note_success(self, uid: str) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if e:
                e.success_count += 1
                e.last_success = self._now()
                e.fails = e.retry_count = 0
                e.breaker_until = ZERO
                e.soft_streak = 0
                e.session_dead_fails = 0
                e.consecutive_fails = 0
                e.degrade_until = ZERO
                self.dirty = True

    def note_failures(self, uid: str) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if not e:
                return
            e.consecutive_fails += 1
            if e.consecutive_fails < self.degrade_threshold:
                self.dirty = True
                return
            e.consecutive_fails = 0
            if e.degrade_until != ZERO and self._now() < e.degrade_until:
                self.dirty = True
                return
            e.degrade_until = self._now() + timedelta(seconds=self._degrade_duration())
            self.dirty = True

    def _degrade_duration(self) -> float:
        d = self.degrade_cooldown if self.degrade_cooldown > 0 else DEFAULT_DEGRADE_COOLDOWN
        mx = self.degrade_max if self.degrade_max > 0 else DEFAULT_DEGRADE_COOLDOWN_MAX
        return min(d, mx)

    # ---- 冷却 ----
    def cooldown(self, uid: str, kind: int, seconds: float, reason: str) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if e:
                e.until = self._now() + timedelta(seconds=seconds)
                e.cool_kind = kind
                e.reason = reason
                e.model_cooldowns = {}
                self.dirty = True

    def cooldown_until_tomorrow_4am(self, uid: str, reason: str) -> None:
        if self.credit_exhausted > 0:
            self.cooldown(uid, COOL_SOFT, self.credit_exhausted, reason)
            return
        now = self._now()
        self.cooldown(uid, COOL_HARD, (next_day_4am(now) - now).total_seconds(), reason)

    def _capped_soft_until(self, now: datetime, reset_at: datetime) -> datetime:
        cap = now + timedelta(seconds=self.soft_rate_max if self.soft_rate_max > 0 else DEFAULT_SOFT_RATE_MAX)
        if reset_at > cap:
            return cap
        if reset_at > now:
            return reset_at
        return now + timedelta(milliseconds=1)

    def _soft_duration(self, base: float, streak: int) -> float:
        if streak <= 1:
            return base
        shift = min(streak - 1, 16)
        d = base * (1 << shift)
        mx = self.soft_rate_max if self.soft_rate_max > 0 else DEFAULT_SOFT_RATE_MAX
        return d if 0 < d <= mx else mx

    def cooldown_soft_rate(self, uid: str, base: float, reset_at: datetime | None, reason: str) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if not e:
                return
            now = self._now()
            if reset_at is not None and reset_at != ZERO:
                e.until = self._capped_soft_until(now, reset_at)
            elif e.cool_kind != COOL_SOFT or now >= e.until:
                d = self._soft_duration(base, e.soft_streak + 1)
                e.soft_streak += 1
                e.until = now + timedelta(seconds=d)
            e.cool_kind = COOL_SOFT
            e.reason = reason
            e.model_cooldowns = {}
            self.dirty = True

    def cooldown_soft_for_model(self, uid: str, base: float, reset_at: datetime | None,
                                model: str, reason: str) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if not e:
                return
            now = self._now()
            if reset_at is not None and reset_at != ZERO:
                e.model_cooldowns[model] = {
                    "until": self._capped_soft_until(now, reset_at), "reset_at": reset_at,
                    "reason": reason, "hits": 0,
                }
            else:
                if e.cool_kind != COOL_SOFT or now >= e.until:
                    d = self._soft_duration(base, e.soft_streak + 1)
                    e.soft_streak += 1
                    e.until = now + timedelta(seconds=d)
                e.cool_kind = COOL_SOFT
                e.reason = reason
                e.model_cooldowns = {}
            self.dirty = True

    def block_model_backoff(self, uid: str, model: str, reason: str) -> None:
        if not uid or not model:
            return
        with self._lock:
            e = self.by_uid.get(uid)
            if not e:
                return
            mc = e.model_cooldowns.get(model)
            hits = (mc["hits"] if mc else 0) + 1
            ttl = MODEL_BLOCK_BASE_TTL * (1 << min(hits - 1, MODEL_BLOCK_SHIFT))
            ttl = min(ttl, MODEL_BLOCK_MAX_TTL)
            e.model_cooldowns[model] = {
                "until": self._now() + timedelta(seconds=ttl), "reset_at": ZERO,
                "reason": reason, "hits": hits,
            }
            self.dirty = True

    def block_model_clear(self, uid: str, model: str) -> None:
        with self._lock:
            e = self.by_uid.get(uid)
            if not e:
                return
            mc = e.model_cooldowns.get(model)
            if mc and mc["reason"].startswith("11102"):
                del e.model_cooldowns[model]
                self.dirty = True

    # ---- 成本台账 ----
    def note_model_cost(self, uid: str, model: str, credit: float, tokens: int) -> None:
        if not uid or not model or tokens <= 0:
            return
        per1k = max(credit / tokens * 1000, 0.0)
        with self._lock:
            e = self.by_uid.get(uid)
            if not e:
                return
            if credit > 0:
                d = int(credit + 0.5)  # int(x+0.5)，非 round()
                d = min(d, e.credits)
                e.credits -= d
                if e.credits_expiring > 0:
                    e.credits_expiring -= min(d, e.credits_expiring)
            now = self._now()
            prev = e.model_cost.get(model)
            if not prev:
                e.model_cost[model] = {"cost_per_1k": per1k, "last_seen": now, "samples": 1}
            else:
                e.model_cost[model] = {
                    "cost_per_1k": prev["cost_per_1k"] * 0.7 + per1k * 0.3,
                    "last_seen": now, "samples": prev["samples"] + 1,
                }
            self.dirty = True

    def model_cost(self, uid: str, model: str) -> tuple[float, bool]:
        e = self.by_uid.get(uid)
        if not e:
            return 0.0, False
        mc, ok = e.model_cost_of(model, self._now())
        return (mc["cost_per_1k"], True) if ok else (0.0, False)

    # ---- 查询 ----
    def _realm_ok(self, e: Entry, realm: str) -> bool:
        return not realm or e.realm == realm

    def _groups_ok(self, e: Entry, groups: list[str] | None) -> bool:
        if not groups:
            return True
        return bool(set(groups) & set(e.groups))

    def available_uids(self, realm: str = "", model: str = "", groups: list[str] | None = None) -> list[str]:
        with self._lock:
            now = self._now()
            out = []
            for uid, e in self.by_uid.items():
                if not self._realm_ok(e, realm) or not self._groups_ok(e, groups):
                    continue
                ok = e.healthy_for_model(now, model) if model else e.healthy(now)
                if ok and not self.in_flight_full(uid):
                    out.append(uid)
            return sorted(out)

    def is_available_for_model(self, uid: str, model: str = "", groups: list[str] | None = None) -> bool:
        """只读可用判据（账号池接线批地基 Spec §1 ①）：groups/健康/在途三重校验。

        与 pick_by_uid_for_model 同判据（Go pool/state.go:419-433 PickByUIDForModelGroups），
        但**零副作用**——不写 last_used、不推进 pick_seq/used_seq。专供 sticky 只读探针，
        避免污染 G1 冻结时钟与 LRU 全序。实选号仍走 pick/pick_by_uid_for_model。
        """
        with self._lock:
            e = self.by_uid.get(uid)
            if not e or not self._groups_ok(e, groups):
                return False
            return e.healthy_for_model(self._now(), model) and not self.in_flight_full(uid)

    def pick_by_uid_for_model(self, uid: str, model: str = "", groups: list[str] | None = None) -> bool:
        with self._lock:
            e = self.by_uid.get(uid)
            if not e or not self._groups_ok(e, groups):
                return False
            now = self._now()
            if not e.healthy_for_model(now, model) or self.in_flight_full(uid):
                return False
            e.last_used = now
            self.pick_seq += 1
            e.used_seq = self.pick_seq
            return True

    def counts(self, realm: str = "") -> dict[str, int]:
        with self._lock:
            now = self._now()
            out = {"total": 0, "healthy": 0, "cooling": 0, "disabled": 0,
                   "in_flight_full": 0, "breaker": 0, "degraded": 0, "manual_disabled": 0,
                   "model_cooled": 0, "in_flight": 0}
            for e in self.by_uid.values():
                if not self._realm_ok(e, realm):
                    continue
                out["total"] += 1
                if e.disabled or e.manual_disabled:
                    out["disabled"] += 1
                elif not e.healthy(now):
                    out["cooling"] += 1
                else:
                    out["healthy"] += 1
                    if self.in_flight_full(e.uid):
                        out["in_flight_full"] += 1
                if e.manual_disabled:
                    out["manual_disabled"] += 1
                if e.breaker_until != ZERO and now < e.breaker_until:
                    out["breaker"] += 1
                if e.degrade_until != ZERO and now < e.degrade_until:
                    out["degraded"] += 1
                if any(c["until"] != ZERO and now < c["until"] for c in e.model_cooldowns.values()):
                    out["model_cooled"] += 1
                out["in_flight"] += self._inflight.get(e.uid, 0)
            return out

    def servable(self, realm: str = "") -> bool:
        with self._lock:
            now = self._now()
            for e in self.by_uid.values():
                if not self._realm_ok(e, realm) or self.in_flight_full(e.uid):
                    continue
                if e.healthy(now) or e.model_exempt():
                    return True
            return False

    def status(self, uid: str) -> dict[str, Any] | None:
        with self._lock:
            e = self.by_uid.get(uid)
            return self._status_of(e) if e else None

    def _status_of(self, e: Entry) -> dict[str, Any]:
        now = self._now()
        cooling = (now < e.until or now < e.breaker_until or now < e.degrade_until)
        remain = 0
        if cooling:
            latest = ZERO
            for t in (e.until, e.breaker_until, e.degrade_until):
                if t != ZERO and (latest == ZERO or t > latest):
                    latest = t
            remain = max(0, int((latest - now).total_seconds() + 0.999))
        reason = e.reason
        if not e.disabled and (e.until == ZERO or now >= e.until):
            reason = ""
        kind = _cool_kind_str(e.cool_kind) if cooling else ""
        if cooling and not reason and e.degrade_until != ZERO and now < e.degrade_until:
            reason, kind = DEGRADE_REASON, "degrade"
        limited = []
        for m in sorted(e.model_cooldowns):
            mc = e.model_cooldowns[m]
            if mc["until"] != ZERO and now < mc["until"]:
                # G18 补缺（additive）：until/reset_at 对齐 Go RateLimitedModel 行
                # （state.go:731-747）——reset_at 无观测时 Go 照样写出零时刻
                # （非指针 time.Time + omitempty 不省略，entry.go:97-100 quirk）。
                limited.append({"model": m, "until": _go_time(mc["until"]),
                                "reset_at": _go_time(mc.get("reset_at")), "reason": mc["reason"]})
        costs = []
        for m in sorted(e.model_cost):
            mc = e.model_cost[m]
            if mc["last_seen"] != ZERO and now - mc["last_seen"] <= timedelta(seconds=MODEL_COST_TTL):
                costs.append({"model": m, "cost_per_1k": mc["cost_per_1k"],
                              "last_seen": _go_time(mc["last_seen"]), "samples": mc["samples"]})
        row = {
            "uid": e.uid, "realm": e.realm, "groups": list(e.groups), "nickname": e.nickname,
            "priority": e.priority, "credits": e.credits,
            "credits_expiring": e.credits_expiring, "cooling": cooling, "cool_kind": kind,
            "cool_remaining_sec": remain, "reason": reason, "soft_streak": e.soft_streak,
            "rate_limited_models": limited, "model_costs": costs,
            "disabled": e.disabled, "disabled_reason": e.reason if e.disabled else "",
            "manual_disabled": e.manual_disabled,
            "manual_reason": e.manual_reason if e.manual_disabled else "",
            "success_count": e.success_count, "err_total": e.err_total,
            "consecutive_fails": e.consecutive_fails,
            "in_flight": self._inflight.get(e.uid, 0), "breaker_fails": e.fails,
            "needs_relogin": e.disabled and (e.session_dead_fails > 0 or "12153" in e.reason),
            "session_dead_fails": e.session_dead_fails,
            "refresh_fail_streak": e.refresh_fail_streak, "last_refresh_err": e.last_refresh_err,
            "token_expired": e.expires_at > 0 and e.expires_at <= now.timestamp(),
            # G18 补缺（additive）：Go Status 缺字段（entry.go:34-120）——until/
            # last_success/last_err/degrade_until/breaker_until 时间 quirk 恒出
            # （非指针 time.Time + omitempty 不省略，零值 = 零时刻字面量）；
            # token_expires_at 恒出（omitempty 折叠由 /status 投影处理）。
            "until": _go_time(e.until), "last_success": _go_time(e.last_success),
            "last_err": _go_time(e.last_err), "degrade_until": _go_time(e.degrade_until),
            "breaker_until": _go_time(e.breaker_until), "token_expires_at": int(e.expires_at),
        }
        if e.refresh_ok_at != ZERO:  # 指针语义（Go *time.Time）：未观测到 → 不写键
            row["refresh_ok_at"] = _go_time(e.refresh_ok_at)
        return row

    def list_status(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._status_of(self.by_uid[u]) for u in sorted(self.by_uid)]

    # ---- 选号 ----
    def _weight_of(self, e: Entry, max_credits: int, now: datetime) -> float:
        w = 1.0
        if max_credits > 0:
            w += e.credits / max_credits * 10
        if e.credits > 0 and e.credits_expiring > 0:
            w += e.credits_expiring / e.credits * 8.0
        if e.last_used == ZERO:
            w += self.idle_weight_max
        else:
            idle = min(max((now - e.last_used).total_seconds() / 3600 * self.idle_weight_per_hour, 0.0),
                       self.idle_weight_max)
            w += idle
        return w

    def _cost_tier(self, e: Entry, model: str, now: datetime) -> tuple[int, float]:
        mc, ok = e.model_cost_of(model, now)
        if not ok:
            return 1, 0.0
        if mc["cost_per_1k"] <= 0:
            return 0, 0.0
        return 2, mc["cost_per_1k"]

    def pick(self, model: str = "", realm: str = "", groups: list[str] | None = None,
             tried: set[str] | None = None) -> str | None:
        with self._lock:
            now = self._now()
            for e in self.by_uid.values():
                e.prune_expired(now)
            cands = [e for e in self.by_uid.values()
                     if not (tried and e.uid in tried)
                     and self._realm_ok(e, realm) and self._groups_ok(e, groups)
                     and (e.healthy_for_model(now, model) if model else e.healthy(now))
                     and not self.in_flight_full(e.uid)]
            if self.priority_mode:
                ranked = [e for e in cands if e.priority > 0]
                if ranked:
                    best = min(e.priority for e in ranked)
                    cands = [e for e in ranked if e.priority == best]
            if not cands:
                return self._pick_earliest_expiry(realm, groups, tried, now)

            max_credits = max((e.credits for e in cands), default=0)
            best_tier = min((self._cost_tier(e, model, now)[0] for e in cands), default=2)
            if self.cost_explore_interval > 0 and best_tier == 0 and model:
                key = realm + "\x1f" + model
                last = self.explore_last.get(key, ZERO)
                if any(self._cost_tier(e, model, now)[0] == 1 for e in cands) and \
                        (last == ZERO or now - last >= timedelta(seconds=self.cost_explore_interval)):
                    self.explore_last[key] = now
                    self.cost_explore_events += 1
                    best_tier = 1
            ws = []
            for e in cands:
                tier, cost1k = self._cost_tier(e, model, now)
                if tier == best_tier:
                    ws.append({"e": e, "w": self._weight_of(e, max_credits, now),
                               "tier": tier, "cost1k": cost1k})
            if len(ws) > 5 and any(abs(w["w"] - ws[0]["w"]) < 1e-9 for w in ws[1:]):
                # PCG 洗牌替身：用注入的 FakeRNG（golden 比 calls 序列）
                for i in range(len(ws) - 1, 0, -1):
                    j = self.rng.int64(i + 1)
                    ws[i], ws[j] = ws[j], ws[i]
            ws.sort(key=lambda x: (x["cost1k"], -x["w"], x["e"].uid))
            cands_all = [x["e"] for x in ws]
            top = ws[:5]
            eligible = [x for x in top if (now - x["e"].last_used).total_seconds() >= self.min_pick_gap
                        or x["e"].last_used == ZERO]
            if not eligible:
                chosen = min(cands_all, key=lambda e: e.used_seq)
            else:
                chosen = self._pick_weighted(eligible)
            chosen.last_used = now
            self.pick_seq += 1
            chosen.used_seq = self.pick_seq
            return chosen.uid

    def _pick_weighted(self, cands: list[dict[str, Any]]) -> Entry:
        weights = []
        total = 0
        for c in cands:
            wi = int(c["w"] * 1_000_000 + 0.5)  # 非 round()
            wi = max(wi, 1)
            weights.append(wi)
            total += wi
        r = self.rng.int64(total)
        acc = 0
        for c, wi in zip(cands, weights):
            acc += wi
            if r < acc:
                return c["e"]
        return cands[-1]["e"]

    def _pick_earliest_expiry(self, realm: str, groups: list[str] | None,
                              tried: set[str] | None, now: datetime) -> str | None:
        best: Entry | None = None
        for e in self.by_uid.values():
            if tried and e.uid in tried or not self._realm_ok(e, realm) or not self._groups_ok(e, groups):
                continue
            if e.disabled or e.manual_disabled:
                continue
            if e.cool_kind == COOL_HARD and e.until != ZERO and now < e.until:
                continue
            if self.in_flight_full(e.uid):
                continue
            exp = e.expiry(now)
            if exp == ZERO:
                continue
            if best is None or exp < best.expiry(now):
                best = e
        if best is None:
            return None
        best.last_used = self._now()
        self.pick_seq += 1
        best.used_seq = self.pick_seq
        return best.uid

    # ---- 持久化（显式 flush，不启后台 goroutine）----
    def load(self) -> None:
        if not self.state_fp or not self.fs.exists(self.state_fp):
            return
        try:
            doc = gojson.loads(self.fs.read_bytes(self.state_fp))
        except Exception:
            return
        for uid, s in (doc.get("accounts") or {}).items():
            e = Entry(uid)
            e.credits = int(s.get("credits", 0) or 0)
            e.priority = int(s.get("priority", 0) or 0)
            e.disabled = bool(s.get("disabled", False))
            e.reason = s.get("reason", "")
            e.manual_disabled = bool(s.get("manual_disabled", False))
            e.manual_reason = s.get("manual_reason", "")
            e.until = _as_dt(s.get("until"))
            e.cool_kind = int(s.get("cool_kind", 0) or 0)
            e.success_count = int(s.get("success_count", 0) or 0)
            e.err_total = max(int(s.get("err_total", 0) or 0), int(s.get("err_count", 0) or 0))
            e.last_success = _as_dt(s.get("last_success"))  # Go stateAccount 保留（往返不丢）
            e.last_err = _as_dt(s.get("last_err"))
            e.soft_streak = int(s.get("soft_streak", 0) or 0)
            e.session_dead_fails = int(s.get("session_dead_fails", 0) or 0)
            e.consecutive_fails = int(s.get("consecutive_fails", 0) or 0)
            e.credits_expiring = min(max(int(s.get("credits_expiring", 0) or 0), 0), e.credits)
            e.retry_count = int(s.get("retry_count", 0) or 0)
            e.breaker_until = _as_dt(s.get("breaker_until"))
            e.degrade_until = _as_dt(s.get("degrade_until"))
            for m, mc in (s.get("model_cooldowns") or {}).items():
                e.model_cooldowns[m] = {"until": _as_dt(mc.get("until")),
                                        "reset_at": _as_dt(mc.get("reset_at")),
                                        "reason": mc.get("reason", ""), "hits": 0}
            for m, mc in (s.get("model_costs") or {}).items():
                e.model_cost[m] = {"cost_per_1k": float(mc.get("cost_per_1k", 0) or 0),
                                   "last_seen": _as_dt(mc.get("last_seen")),
                                   "samples": int(mc.get("samples", 0) or 0)}
            self.by_uid[uid] = e

    def _snapshot_obj(self) -> dict[str, Any]:
        accounts: dict[str, Any] = {}
        for uid, e in self.by_uid.items():
            a: dict[str, Any] = {
                "credits": e.credits, "priority": e.priority, "disabled": e.disabled,
                "manual_disabled": e.manual_disabled, "err_total": e.err_total,
                "soft_streak": e.soft_streak, "session_dead_fails": e.session_dead_fails,
                "consecutive_fails": e.consecutive_fails, "credits_expiring": e.credits_expiring,
            }
            if e.reason:
                a["reason"] = e.reason
            if e.manual_reason:
                a["manual_reason"] = e.manual_reason
            if e.until != ZERO:
                a["until"] = _go_time(e.until)
            a["cool_kind"] = e.cool_kind
            # Go stateAccount LastSuccess/LastErr（omitempty 对 time.Time 零值不生效
            # = 恒写）：往返不丢，运维从 state.json 直接看到最后成败时刻。
            a["last_success"] = _go_time(e.last_success)
            a["last_err"] = _go_time(e.last_err)
            for k, v in (("success_count", e.success_count), ("retry_count", e.retry_count)):
                if v:
                    a[k] = v
            if e.breaker_until != ZERO:
                a["breaker_until"] = _go_time(e.breaker_until)
            if e.degrade_until != ZERO:
                a["degrade_until"] = _go_time(e.degrade_until)
            if e.model_cooldowns:
                a["model_cooldowns"] = {m: {k: _go_time(v) if isinstance(v, datetime) else v
                                            for k, v in c.items() if k != "hits"}
                                        for m, c in e.model_cooldowns.items()}
            if e.model_cost:
                a["model_costs"] = {m: {"cost_per_1k": c["cost_per_1k"],
                                        "last_seen": _go_time(c["last_seen"]),
                                        "samples": c["samples"]}
                                    for m, c in e.model_cost.items()}
            accounts[uid] = a
        return {"accounts": accounts}

    def save(self, forced: bool = False) -> None:
        with self._lock:
            if not self.state_fp:
                return
            if not forced and not self.dirty:
                return
            raw = gojson.dumps(self._snapshot_obj(), indent="  ")
            import posixpath
            d = posixpath.dirname(self.state_fp)
            if d:
                self.fs.makedirs(d, 0o755)
            tmp = self.state_fp + ".tmp"
            self.fs.write_bytes(tmp, raw, 0o600)
            self.fs.rename(tmp, self.state_fp)
            self.dirty = False

    def flush(self) -> None:
        self.save()

    # ---- watch 热重载（显式 tick，不启 goroutine）----
    @staticmethod
    def _dir_fingerprint(fs: FakeFS, dir: str) -> tuple[str, bool]:
        try:
            names = fs.read_dir(dir)
        except Exception:
            return "", False
        parts = []
        for n in names:
            if not n.endswith(".json"):
                continue
            p = dir.rstrip("/") + "/" + n
            try:
                st = fs.stat(p)
            except Exception:
                continue
            mt = st.mtime
            dt = (datetime.fromtimestamp(mt, tz=timezone.utc)
                  if isinstance(mt, (int, float)) else _as_dt(mt))
            parts.append(f"{n}|{_go_time(dt)}|{st.size}")
        return "\n".join(sorted(parts)), True

    def start_watch(self, dir: str, fs: FakeFS | None = None) -> bool:
        """建立指纹基线（不触发同步）。返回目录是否可读（空目录合法：指纹=空串）。"""
        target = fs or self.fs
        self._watch_dir = dir
        fp, ok = self._dir_fingerprint(target, dir)
        self._watch_base = fp if ok else None
        return ok

    def watch_tick(self, loader: Callable[[str], list[dict[str, Any]]]) -> bool:
        """受控调度一次 watch 检查：指纹变化才重载，返回是否重载。"""
        if not self._watch_dir:
            return False
        fp, ok = self._dir_fingerprint(self.fs, self._watch_dir)
        if not ok or fp == self._watch_base:
            return False
        self._watch_base = fp
        self.sync_to_dir(loader(self._watch_dir))
        return True
