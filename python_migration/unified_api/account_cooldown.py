"""L1 账号级冷却闸（2026-12-11 用户切换优先级铁律）。

铁律：同一平台内先把账号用尽（L1 账号级 failover），只有该平台全部账号都
积分耗尽或彻底不可用时，才切换到另一个平台（L2 provider 级 failover）。

本模块只负责**账号维度**的冷却状态，与 provider 级冷却（CodeArtsCooldown/
loomy_cool）正交、互不干扰：
- provider 级冷却 = 整家跳过（L2 语义，Go 保真 60s / D′ 180s / loomy 600s）；
- 账号级冷却   = 单号跳过，同一 provider 的其他号仍可尝试（L1 语义）。

设计纪律（对齐 CodeArtsCooldown）：
- 进程内存态、线程安全（Lock），零三方、零 IO、import 单向；
- 冷却键 = 账号稳定标识（uid/name/access_key_id 前 8 位），**绝不写入凭据**；
- ``note_failure`` 打窗口（可配秒数，默认 180s = codearts 会话滞留 TTL 上界），
  ``note_success`` 清窗口；``cooling`` 只读判定；``snapshot`` 供运维/测试。
- 未注入 dispatcher（None）时零行为变化——L1 是可选增强，不是默认路径。
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

__all__ = ["ACCOUNT_COOL_BASE_SECONDS", "AccountCooldown", "account_identity"]

ACCOUNT_COOL_BASE_SECONDS = 180  # 对齐 codearts 会话滞留 TTL 1~3 分钟上界
_UTC = timezone.utc


def account_identity(account: Any) -> str:
    """账号稳定标识（非密钥）：用于冷却键与流水归属，绝不落 AK/SK/Cookie/STS。

    取值优先级：uid → name → access_key_id（截前 8 位）。全空返回 ""，
    调用方据此视为"无身份账号"——不做冷却（避免所有匿名账号共用一个键互相踩）。
    """
    if not isinstance(account, dict):
        return ""
    for k in ("uid", "name"):
        v = str(account.get(k) or "").strip()
        if v:
            return v[:64]
    ak = str(account.get("access_key_id") or "").strip()
    return "ak:" + ak[:8] if ak else ""


class AccountCooldown:
    """进程内账号级冷却；键 = 账号标识（account_identity），线程安全。

    每个账号独立窗口与 streak：某账号失败只冷却它自己，同 provider 其他账号照常参与 L1。
    """

    def __init__(self, *, now_fn: Callable[[], datetime] | None = None,
                 base_seconds: int = ACCOUNT_COOL_BASE_SECONDS) -> None:
        self._now = now_fn or (lambda: datetime.now(_UTC))
        self._base = base_seconds
        self._until: dict[str, datetime] = {}
        self._lock = threading.Lock()

    def cooling(self, identity: str, now: datetime | None = None) -> bool:
        """账号是否在冷却窗内；空标识恒 False（匿名账号不冷却）。"""
        if not identity:
            return False
        at = now or self._now()
        with self._lock:
            u = self._until.get(identity)
            return u is not None and at < u

    def note_failure(self, identity: str, *, seconds: int | None = None,
                     now: datetime | None = None) -> int:
        """账号失败 → 打窗口，返回本次秒数。空标识 no-op 返回 0。"""
        if not identity:
            return 0
        at = now or self._now()
        secs = self._base if seconds is None else max(0, int(seconds))
        with self._lock:
            self._until[identity] = at + timedelta(seconds=secs)
        return secs

    def note_success(self, identity: str) -> None:
        """账号成功 → 清窗口（幂等）。"""
        if not identity:
            return
        with self._lock:
            self._until.pop(identity, None)

    def snapshot(self) -> dict[str, int]:
        """只读快照：{account_identity: 剩余冷却秒数}（已过期的键不返回）。"""
        at = self._now()
        with self._lock:
            return {k: max(0, int((u - at).total_seconds()))
                    for k, u in self._until.items() if at < u}
