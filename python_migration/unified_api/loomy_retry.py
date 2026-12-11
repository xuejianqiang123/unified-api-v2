"""Loomy 繁忙自愈重试（2026-12-11，社区 dsh-router-loomy §7.3 借鉴）。

上游 `/web/api` 在并发/任务冲突时返回 HTTP 200 + JSON 业务错误
（`CHAT_SUBMISSION_CONFLICT` / `ATHENA_TASK_EXECUTION_FAILED` 等），本仓
`failclass.classify_2xx_error` 归一为 502 transient。若失败即跨平台，面板每轮红行。

社区实测正解：对繁忙错误**就地退避 2s / 4s 重试最多 2 次**，用尽再上报；
带重置时刻的配额错误不重试。本组件把该策略封装为可注入的 callable，dispatch
仅在 loomy 候选调用。

纪律：零三方、零 IO（sleep 注入）、import 单向；不碰 failclass/冷却/其他 provider。
"""
from __future__ import annotations

import time
from typing import Any, Callable

__all__ = ["LOOMY_RETRY_DELAYS", "LoomyRetry", "make_loomy_retry"]

LOOMY_RETRY_DELAYS = (2.0, 4.0)  # 社区实测 2s/4s，最多 2 次


class LoomyRetry:
    """对 transient 失败做有界退避重试；成功或不可重试立即返回。

    ``call_once`` 每次返回带 .ok/.cls 的 outcome（dispatch 已做 2xx 归一）。
    只重试 ``cls == failclass.TRANSIENT``；其余分类（MODEL_UNAVAILABLE/BAD_REQUEST/
    RATE_LIMIT 等）一次即返回。sleep_fn 注入以便判据零等待。
    """

    def __init__(self, *, delays: tuple[float, ...] = LOOMY_RETRY_DELAYS,
                 sleep_fn: Callable[[float], None] | None = None,
                 failclass_mod: Any = None,
                 on_transient: Callable[[Any], None] | None = None) -> None:
        self.delays = tuple(delays)
        self._sleep = sleep_fn or time.sleep
        self._fc = failclass_mod
        # 每次 transient 失败、退避前调用（dispatch 用它清失效的 conversationId，
        # 让下次 _call_once 用空 cid 重建会话——专治上游 task 冲突）。异常吞掉。
        self._on_transient = on_transient

    def __call__(self, call_once: Callable[[], Any],
                 on_transient: Callable[[Any], None] | None = None) -> Any:
        fc = self._fc
        if fc is None:
            from python_migration.unified_api import failclass
            fc = failclass
        hook = on_transient or self._on_transient
        outcome = call_once()
        for delay in self.delays:
            if outcome is None or outcome.ok:
                return outcome
            if outcome.cls != fc.TRANSIENT:
                return outcome
            if hook is not None:
                try:
                    hook(outcome)
                except Exception:
                    pass
            self._sleep(delay)
            outcome = call_once()
        return outcome


def make_loomy_retry(*, failclass_mod: Any = None) -> LoomyRetry:
    """生产装配：默认 2s/4s 退避、真实 sleep。"""
    return LoomyRetry(failclass_mod=failclass_mod)
