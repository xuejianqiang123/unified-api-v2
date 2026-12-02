"""排程抖动与唤醒点（Go internal/scheduler 逐字镜像，冷备树 20261129 权威）。

两层确定性派生（Spec §3.2，跨语言向量见 tests/test_scheduler_jitter_vectors.py）：
- L1 jitterOffset：FNV-1a(kind 与名义时点) % 窗口秒（scheduler.go:209-225）；
- L2 scheduledSlot：sha256(seed\\0day\\0hour\\0kind 枚举值) 前 8 字节大端 % (秒数+1)
  （random_schedule.go:39-59）；注意 Go 在 identity 里用的是 taskKind 的 %d 枚举
  值而非名字，且 salt 为空时不参与 FNV 输入——两处都与散文描述有别，以源码为准。

L3 账号间抖动是随机（非确定）层，落 core.account_gap。本模块零副作用、零 IO。
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Iterator, Mapping, Protocol

KINDS = ("checkin", "travel", "activity", "keepalive", "school", "cat")
# Go taskKind iota（scheduler.go:262）：scheduledSlot 的 %d 用此数值，名字只进 FNV。
KIND_INDEX = {kind: i for i, kind in enumerate(KINDS)}
_FNV_BASIS = 2166136261
_FNV_PRIME = 16777619


class ScheduleLike(Protocol):
    """next_wake 消费的最小排程面；core.ScheduleSpec 满足。"""

    hours: Mapping[str, tuple[int, ...] | list[int]]
    enabled: Mapping[str, bool]
    jitter_minutes: int
    jitter_salt: str
    random_delay_minutes: int
    random_delay_seed: str


def _fnv_update(h: int, data: bytes) -> int:
    for b in data:
        h = ((h ^ b) * _FNV_PRIME) & 0xFFFFFFFF
    return h


def fnv1a_32(data: bytes | str) -> int:
    """Go hash/fnv.New32a（FNV-1a 32 位）；str 按 UTF-8 喂入（fmt %s 同款）。"""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return _fnv_update(_FNV_BASIS, raw)


# 安全说明（门禁误报依据）：E29 SENSITIVE_ROUTE 命中为相邻引号对把
# f"...".encode("utf-8") 中 .encode( 的 "code" 子串截取为敏感路由关键词；本模块是纯
# 确定性派生函数集合，零 HTTP 端点、零请求处理，速率限制（rate_limit）语义不适用。
def jitter_offset(kind: str, nominal: datetime, jitter_minutes: int,
                  salt: str = "") -> timedelta:
    """任务级确定性偏移（scheduler.go:209-225）：salt 非空时先喂 salt + "|"。

    名义时点只取「日期+小时」（Format("2006-01-02T15")），同日同小时偏移固定；
    jitter_minutes <= 0 返回 0（精确整点、零行为变化）。
    """
    if jitter_minutes <= 0:
        return timedelta(0)
    secs = jitter_minutes * 60
    if secs <= 0:
        return timedelta(0)
    h = _fnv_update(_FNV_BASIS, f"{salt}|".encode("utf-8")) if salt else _FNV_BASIS
    name = kind if kind in KIND_INDEX else "unknown"  # Go taskKind.String 默认分支
    h = _fnv_update(h, f"{name}|{nominal:%Y-%m-%dT%H}".encode("utf-8"))
    return timedelta(seconds=h % secs)


def _candidate_days(now: datetime) -> Iterator[datetime]:
    """Go 的 for d:=0; d<2; d++：今天与明天，Location 随 now（跨月由 timedelta 处理）。"""
    for d in (0, 1):
        yield now + timedelta(days=d)


def next_fire(now: datetime, hours: tuple[int, ...] | list[int], kind: str,
              jitter_minutes: int, salt: str = "") -> datetime | None:
    """now 之后最近触发点（scheduler.go:233）。偏移只在定下日期之后施加：先算
    今天的名义时点加偏移，已过则改用明天的名义时点重算偏移（跨日不串日期）。"""
    earliest: datetime | None = None
    for hour in hours:
        for base in _candidate_days(now):
            nominal = datetime(base.year, base.month, base.day, hour,
                               0, 0, 0, tzinfo=base.tzinfo)
            at = nominal + jitter_offset(kind, nominal, jitter_minutes, salt)
            if at <= now:
                continue
            if earliest is None or at < earliest:
                earliest = at
            break
    return earliest


def scheduled_slot(day: datetime, hour: int, kind: str, seed: str = "",
                   random_delay_minutes: int = 0) -> datetime:
    """小时内确定性槽位（random_schedule.go:39-59）：同日同参同槽，重启稳定。

    minutes>60 夹到 60；60 分钟时秒数夹到 3599，保证最后槽位 59:59 不越到下一小时。
    seed 是部署私有盐（Go Scheduler.Config.RandomDelaySeed），不得打印。
    """
    at = datetime(day.year, day.month, day.day, hour, 0, 0, 0, tzinfo=day.tzinfo)
    minutes = random_delay_minutes
    if minutes <= 0:
        return at
    if minutes > 60:
        minutes = 60
    seconds = minutes * 60
    if seconds >= 3600:
        seconds = 3599
    if kind not in KIND_INDEX:
        raise ValueError(f"unknown task kind: {kind}")
    identity = f"{seed}\x00{at:%Y-%m-%d}\x00{hour}\x00{KIND_INDEX[kind]}"
    digest = hashlib.sha256(identity.encode("utf-8")).digest()
    offset = int.from_bytes(digest[:8], "big") % (seconds + 1)
    return at + timedelta(seconds=offset)


def fire_at(now: datetime, hours: tuple[int, ...] | list[int], kind: str, *,
            jitter_minutes: int = 0, jitter_salt: str = "",
            random_delay_minutes: int = 0, random_delay_seed: str = "") -> datetime | None:
    """按配置选择抖动模式（scheduler.go:290）：random_delay_minutes>0 走 L2 槽位，
    否则走 L1 nextFire。两模式都确定性，重启后同一槽位稳定。"""
    if random_delay_minutes > 0:
        earliest: datetime | None = None
        for base in _candidate_days(now):
            midnight = datetime(base.year, base.month, base.day, tzinfo=base.tzinfo)
            for hour in hours:
                at = scheduled_slot(midnight, hour, kind, random_delay_seed,
                                    random_delay_minutes)
                if at <= now:
                    continue
                if earliest is None or at < earliest:
                    earliest = at
        return earliest
    return next_fire(now, hours, kind, jitter_minutes, jitter_salt)


def next_wake(now: datetime, spec: ScheduleLike,
              armed_retries: Mapping[str, datetime] | None = None,
              ) -> tuple[datetime | None, list[str]]:
    """最近唤醒时刻 + 该刻全部任务（scheduler.go:314）。禁用任务不进候选；
    已排未耗重试（含未来时刻）也参与竞争；同刻同类去重，避免同账号被派两遍。"""
    slots: list[tuple[datetime, str]] = []
    for kind in KINDS:
        if not spec.enabled.get(kind, False):
            continue
        at = fire_at(now, tuple(spec.hours.get(kind, ())), kind,
                     jitter_minutes=spec.jitter_minutes,
                     jitter_salt=spec.jitter_salt,
                     random_delay_minutes=spec.random_delay_minutes,
                     random_delay_seed=spec.random_delay_seed)
        if at is not None:
            slots.append((at, kind))
    for kind, at in (armed_retries or {}).items():
        if kind in KIND_INDEX and spec.enabled.get(kind, False):
            slots.append((at, kind))
    if not slots:
        return None, []
    earliest = min(at for at, _ in slots)
    kinds: list[str] = []
    seen: set[str] = set()
    for at, kind in slots:
        if at != earliest or kind in seen:
            continue
        seen.add(kind)
        kinds.append(kind)
    return earliest, kinds
