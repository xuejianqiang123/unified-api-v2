"""CodeArts provider 级冷却闸（Go internal/server/codearts_cooldown.go:20-69 逐字镜像）。

codearts 是单账号进程内 provider——一次 TPM 限流影响整个 provider，冷却维度是
「provider」不是「账号」（区别于 pool 的账号级冷却）。窗口内跳过该候选、到期自动
恢复；连续触发指数退避（60s 起、翻倍、硬上限 30m），成功清 streak 但**不清窗口**
（避免一次兜底探测把仍限流的上游重新放行）。

零三方、零 IO、import 单向；不碰 relay.json、不新增 config 开关。
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

__all__ = ["CODEARTS_COOL_BASE_SECONDS", "CODEARTS_COOL_MAX_SECONDS",
           "CodeArtsCooldown", "backoff_seconds"]

CODEARTS_COOL_BASE_SECONDS = 60   # Go codeartsCoolBase
CODEARTS_COOL_MAX_SECONDS = 30 * 60  # Go codeartsCoolMax
_UTC = timezone.utc


def backoff_seconds(streak: int, base: int = CODEARTS_COOL_BASE_SECONDS) -> int:
    """Go codearts_cooldown.go:53-60：base<<(streak-1)，shift cap 10，上限 30m。"""
    if base <= 0:
        base = CODEARTS_COOL_BASE_SECONDS
    shift = min(max(streak - 1, 0), 10)  # 防 1<<n 溢出（Go shift>10 cap）
    return min(base * (1 << shift), CODEARTS_COOL_MAX_SECONDS)


class CodeArtsCooldown:
    """进程内 provider 级冷却；线程安全（atomic.Int64 的 Python 等价 = Lock）。"""

    def __init__(self, *, now_fn: Callable[[], datetime] | None = None,
                 base_seconds: int = CODEARTS_COOL_BASE_SECONDS) -> None:
        self._now = now_fn or (lambda: datetime.now(_UTC))
        self._base = base_seconds
        self._until: datetime | None = None
        self._streak = 0
        self._lock = threading.Lock()

    def cooling(self, now: datetime | None = None) -> bool:
        """Go :34-37：untilUnix>0 && now.Unix()<untilUnix。"""
        at = now or self._now()
        with self._lock:
            return self._until is not None and at < self._until

    def note_rate_limit(self, now: datetime | None = None) -> int:
        """Go :41-63：窗口内累加 streak（新一轮从 1 起），延长冷却，返回本次秒数。"""
        at = now or self._now()
        with self._lock:
            if self._until is not None and at < self._until:
                self._streak += 1
            else:
                self._streak = 1
            secs = backoff_seconds(self._streak, self._base)
            self._until = at + timedelta(seconds=secs)
            return secs

    def note_success(self) -> None:
        """Go :67-69：成功清 streak，**不清 until**（窗口自然到期）。"""
        with self._lock:
            self._streak = 0

    def snapshot(self) -> dict[str, int]:
        """只读快照（运维/测试）：streak + 剩余冷却秒数（0=未冷却）。"""
        at = self._now()
        with self._lock:
            left = 0
            if self._until is not None and at < self._until:
                left = max(0, int((self._until - at).total_seconds()))
            return {"streak": self._streak, "cooldown_seconds": left}
