"""进程内 in_flight 活动请求计数器（契约 §1.9，v1.6 保版）。

「在途 = 已开始未完成」语义在 activity.jsonl 里不存在（流水只有已完成请求的行），
必须进程态——本计数器是 v1.6 唯一运行面新增。语义（实现判读，已登记契约注记）：
**归因粒度 = provider 尝试**——prod_dispatch 在每次 `_call_provider` 外围
incr / try-finally decr；failover 切换时计数随之迁移（先试哪家就计在哪家），
不重复计数、不跨家多计。进程重启归零是契约明写语义（内存态如实，不许为此落盘）。

线程安全（并发请求各自 incr/decr）；计数永不为负——decr 缺对时钳 0
（在途数语义上不可能为负，负数是 bug 产物不上 UI）。

安全说明（门禁误报依据）：纯内存计数器，无 HTTP 端点、无凭据、无落盘，
无登录/短信/支付类敏感面（rate_limit 不适用）。
"""
from __future__ import annotations

import threading

__all__ = ["InFlightCounter"]


class InFlightCounter:
    """按 provider 计的活动请求数；incr/decr 成对（try/finally 保证归还）。"""

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}
        self._lock = threading.Lock()

    def incr(self, provider: str) -> None:
        with self._lock:
            self._counts[provider] = self._counts.get(provider, 0) + 1

    def decr(self, provider: str) -> None:
        with self._lock:
            v = self._counts.get(provider, 0)
            self._counts[provider] = v - 1 if v > 0 else 0

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)
