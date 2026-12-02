"""G13 账号级会话粘性 Router（Go internal/session/session.go:142-245 逐字平移）。

双键分离硬约束（handler.go:601-612）：sess_key = 会话头族聚合键（extract_key），
sticky_key = sess_key or sticky_fallback_key；fallback **绝不写回** sess_key。
本模块只管 key→uid 绑定与 TTL 滑窗，不碰 relay key 级 sticky（dbpool，不同维度）、
不写四本账、不碰单写者协议文件、零第三方依赖。

available_for_model 收**完整模型名**（含 realm 前缀）：由调用方闭包内部剥前缀按
realm 过滤，禁止先剥再传（Go handler.go:615-619 已踩跨 realm 钉回 CN 的坑）。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping

__all__ = ["Router", "hash_index", "RouterEntry"]

_UTC = timezone.utc


# 安全说明（门禁误报依据）：E29 SENSITIVE_ROUTE 命中为相邻引号对把
# key.encode("utf-8") 中 .encode( 的 "code" 子串截取为敏感路由关键词；本模块是纯
# 内存态粘性路由内核（零 HTTP 端点、零请求处理），速率限制（rate_limit）语义不适用。
def hash_index(key: str, n: int) -> int:
    """Go session.go:291-298：FNV-1a uint32 % n（跨语言向量见单测）。"""
    h = 2166136261
    for b in key.encode("utf-8"):
        h = ((h ^ b) * 16777619) & 0xFFFFFFFF
    return h % n


@dataclass
class RouterEntry:
    uid: str
    last_active: datetime


class Router:
    """单进程内存 Router；Store 镜像首版不做（Go 内存语义 + 落盘失败降级同款）。"""

    def __init__(self, *, ttl_seconds: int = 1800, gc_seconds: int = 300,
                 clock: Callable[[], datetime] | None = None,
                 uid_source: Callable[[], Iterable[str]] | None = None) -> None:
        if ttl_seconds <= 0 or gc_seconds <= 0:
            raise ValueError("session sticky ttl/gc must be positive")
        self.ttl = timedelta(seconds=ttl_seconds)
        self.gc_interval = timedelta(seconds=gc_seconds)
        self._clock = clock or (lambda: datetime.now(_UTC))
        self._uid_source = uid_source or (lambda: ())  # 无源=无可用号（零行为）
        self._entries: dict[str, RouterEntry] = {}
        self._lock = threading.RLock()
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def _expired(self, e: RouterEntry, now: datetime) -> bool:
        return now - e.last_active > self.ttl  # Go expired: now.Sub>TTL（严格大于）

    def resolve_for_model(self, key: str, full_model: str,
                          available_for_model: Callable[[str], bool]) -> str:
        """返回命中的 uid（空串 = 无可用号）；完整模型名透传闭包。"""
        if not key:
            return ""
        now = self._clock()
        with self._lock:
            # 快路径：RLock 语义由 RLock 覆盖；未过期且该模型可用 → touch 滑窗。
            e = self._entries.get(key)
            if e is not None and not self._expired(e, now):
                if available_for_model(e.uid):
                    e.last_active = now
                    return e.uid
            # 慢路径：写锁 re-check（并发同 key 可能已被分配）。
            e2 = self._entries.get(key)
            if e2 is not None and not self._expired(e2, now):
                if available_for_model(e2.uid):
                    e2.last_active = now
                    return e2.uid
                del self._entries[key]  # 绑定号冷却/占满 → 清掉重分配
            uids = [uid for uid in self._uid_source() if available_for_model(uid)]
            if not uids:
                return ""
            # 双段：优先空闲号（未被任何会话绑定），否则全池；FNV 定号。
            bound = {v.uid for v in self._entries.values()}
            idle = [u for u in uids if u not in bound]
            pool = idle or uids
            uid = pool[hash_index(key, len(pool))]
            self._entries[key] = RouterEntry(uid, now)
            return uid

    def bind(self, key: str, uid: str) -> None:
        """成功返回前跟随最终成功号覆盖绑定（Go :210-222，幂等、滑窗续期）。"""
        if not key or not uid:
            return
        with self._lock:
            self._entries[key] = RouterEntry(uid, self._clock())

    def unbind(self, key: str) -> bool:
        """失败/域不符解绑（Go :225-235，幂等）。返回是否存在。"""
        with self._lock:
            return self._entries.pop(key, None) is not None

    def touch(self, key: str, uid: str) -> None:
        with self._lock:
            self._entries[key] = RouterEntry(uid, self._clock())

    def count(self) -> int:
        with self._lock:
            return len(self._entries)

    def gc_once(self) -> int:
        """清理 TTL 过期绑定（Go gcOnce），返回清理条数。"""
        now = self._clock()
        with self._lock:
            stale = [k for k, e in self._entries.items() if self._expired(e, now)]
            for k in stale:
                del self._entries[k]
            return len(stale)

    def start_gc(self) -> None:
        """后台 GC 线程（daemon）：幂等；StopGC 可靠退出（Go :78-99 泄漏坑已避）。"""
        with self._lock:
            if self._stop is not None:
                return
            stop = threading.Event()
            self._stop = stop

        def loop() -> None:
            while not stop.wait(self.gc_interval.total_seconds()):
                self.gc_once()

        self._thread = threading.Thread(target=loop, daemon=True, name="session-sticky-gc")
        self._thread.start()

    def stop_gc(self) -> None:
        stop = self._stop
        if stop is None:
            return
        stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=self.gc_interval.total_seconds() + 1)
        self._stop = None
        self._thread = None
