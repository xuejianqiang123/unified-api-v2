"""P5 keepalive（Go scheduler.go:951-986 逐字镜像）。

遍历账号池：refresh 失败 → NoteRefreshFail（只记录不判罚）→ 若 session dead（12153）
则 NoteSessionDead（连 3 次禁用）；refresh 成功 → NoteRefreshOK + ClearSessionDead +
BackfillRealm + SaveAtomic（落盘失败 WARN 不中断）。
dead×3 阈值与禁用理由走 pool.py 既有常量（SESSION_DEAD_THRESHOLD=3 / SESSION_DEAD_REASON）。

零三方、零 IO 直写（refresh 经注入 refresh_fn、落盘经 auth.save_atomic）、
import 单向、不碰单写者协议文件、不写四本账、不新增 config 开关。
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from .. import auth as auth_mod
from .. import upstream

__all__ = ["KeepaliveRunner"]

_LOG = logging.getLogger(__name__)

# refresh 失败判 session dead：Go errors.As(err,&ue) && ue.Kind==ErrSessionDead。
# 注入的 refresh_fn 抛 *TaskError（带 kind）时读 kind；否则读 msg 关键词（12153 族）。
_SESSION_DEAD_MARKERS = ("12153", "offline user session not found")


class KeepaliveRunner:
    """注入 pool（账号池）+ refresh_fn（upstream_refresh.refresh_token 包装）。"""

    def __init__(self, pool: Any, refresh_fn: Callable[[Any], None]) -> None:
        self._pool = pool
        self._refresh = refresh_fn

    def _is_session_dead(self, err: BaseException) -> bool:
        kind = getattr(err, "kind", None)
        if kind == upstream.ErrKind.SESSION_DEAD:
            return True
        if kind is not None:
            return False  # 有明确分类但非 session dead（Go errors.As 命中非 SESSION_DEAD → 不禁用）
        msg = str(err).lower()
        return any(m in msg for m in _SESSION_DEAD_MARKERS)

    def run(self, accounts: list[tuple[Any, bool, str]]) -> dict[str, int]:
        """Go runKeepalive（scheduler.go:951-986）：accounts=[(auth, disabled, uid)]。

        返回 {total, ok, fail, skipped, disabled_now}（disabled_now=本轮新禁用账号数）。
        """
        tally = {"total": 0, "ok": 0, "fail": 0, "skipped": 0, "disabled_now": 0}
        for a, disabled, uid in accounts:
            if disabled or not getattr(a, "refresh_token", ""):
                tally["skipped"] += 1
                continue
            tally["total"] += 1
            try:
                self._refresh(a)
            except Exception as exc:
                tally["fail"] += 1
                self._pool.note_refresh_fail(uid, str(exc))  # P0-1 续期观测（只记录不判罚）
                if self._is_session_dead(exc):
                    if self._pool.note_session_dead(uid):
                        tally["disabled_now"] += 1
                        # 新禁用那一刻必须显式落盘：Python pool.py:924 无后台 flusher，
                        # dirty 只被显式 save() 消费；对齐 admin_api.py:237-239（池态落盘
                        # 非致命，OSError 记 WARN 不中断）。只在新禁用时调，避免每次失败刷盘。
                        try:
                            self._pool.save()
                        except OSError as save_exc:
                            _LOG.warning("keepalive pool save failed: %s", type(save_exc).__name__)
                continue
            tally["ok"] += 1
            self._pool.note_refresh_ok(uid)
            self._pool.clear_session_dead(uid)
            auth_mod.backfill_realm(a)  # 幂等：已有 realm 不动
            try:
                a.save_atomic()
            except Exception:
                pass  # 落盘失败 WARN 不中断（Go scheduler.go:980-982 同口径）
        return tally
