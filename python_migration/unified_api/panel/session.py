"""面板会话纯逻辑（契约 表二）：凭据校验 + token 签发/校验/撤销 + 登录防暴力破解。

纪律（契约 §1.5）：**不碰磁盘、不读真实时钟**——时间全部经注入的 now()（epoch 秒），
随机源可经 secrets 模块（token_urlsafe(32)）；纯逻辑单测不依赖真实时间。

定案落点（表二）：
- 凭据 = config.panel.auth「用户名:密码」按**第一个冒号**切分；缺失/空密码/格式错 → disabled（fail-closed）；
- 会话 = 随机 token + 内存表，服务端只存 sha256(token) 前 16 位 hex（审计用前 8 位），明文只进 cookie；
- 过期 = 绝对 24h + 空闲 2h 滑动续期（validate 命中即滑动）；上限 5 条，超限踢最旧；
- 比较 = hmac.compare_digest + 固定约 100ms 延迟（成功/失败同样延迟，不泄漏时序）；
- 防暴力破解（rate_limit 落地）= per-IP + 全局双维度：连续 5 次失败锁 60s，再犯指数翻倍封顶 15min，成功即清零。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any, Callable

__all__ = ["COOKIE_NAME", "PanelAuth", "SessionStore", "token_fp"]

COOKIE_NAME = "wb2api_panel"

ABSOLUTE_TTL_S = 24 * 3600.0     # 绝对 24h
IDLE_TTL_S = 2 * 3600.0          # 空闲 2h 滑动续期
MAX_SESSIONS = 5                 # 上限 5 条，超限踢最旧
LOCK_THRESHOLD = 5               # 连续 5 次失败
LOCK_BASE_S = 60.0               # 首次锁 60s
LOCK_MAX_S = 15 * 60.0           # 封顶 15min
LOGIN_DELAY_S = 0.1              # 固定约 100ms（对齐 shadow_auth 比较纪律）


def token_fp(token: str) -> str:
    """sha256(token) 全 hex（取前 16 位=会话表键，前 8 位=审计 key 字段）。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class PanelAuth:
    """config.panel.auth 解析结果。reason 只进启动日志，响应不回显（防探测）。"""

    def __init__(self, username: str, password: str, *,
                 enabled: bool = True, reason: str = "") -> None:
        self.username = username
        self.password = password
        self.enabled = enabled
        self.reason = reason

    @classmethod
    def parse(cls, raw: Any) -> "PanelAuth":
        """「用户名:密码」按第一个冒号切分；任何异常形态 → disabled（绝不回退默认口令）。"""
        if not isinstance(raw, str) or not raw.strip():
            return cls("", "", enabled=False, reason="panel.auth 缺失或为空")
        user, sep, pw = raw.partition(":")
        if not sep or not user.strip() or not pw:
            return cls("", "", enabled=False,
                       reason="panel.auth 格式错（须「用户名:密码」且密码非空）")
        return cls(user.strip(), pw)

    def check(self, username: str, password: str, *,
              sleep: Callable[[float], None] = time.sleep) -> bool:
        """常量时间比较（双字段都比较、不短路）+ 固定延迟；比较结果唯一出口。"""
        ok_u = hmac.compare_digest(username.encode("utf-8"), self.username.encode("utf-8"))
        ok_p = hmac.compare_digest(password.encode("utf-8"), self.password.encode("utf-8"))
        sleep(LOGIN_DELAY_S)
        return bool(ok_u & ok_p)


class SessionStore:
    """内存会话表 + 防暴力破解计数。线程安全由调用方（路由单线程事件循环）保证不竞态写。"""

    def __init__(self, *, now: Callable[[], float],
                 absolute_s: float = ABSOLUTE_TTL_S, idle_s: float = IDLE_TTL_S,
                 max_sessions: int = MAX_SESSIONS, lock_threshold: int = LOCK_THRESHOLD,
                 lock_base_s: float = LOCK_BASE_S, lock_max_s: float = LOCK_MAX_S) -> None:
        self._now = now
        self._absolute_s = float(absolute_s)
        self._idle_s = float(idle_s)
        self._max_sessions = int(max_sessions)
        self._lock_threshold = int(lock_threshold)
        self._lock_base_s = float(lock_base_s)
        self._lock_max_s = float(lock_max_s)
        self._sessions: dict[str, dict[str, Any]] = {}  # fp16 -> 记录（表二字段）
        self._locks: dict[str, dict[str, float]] = {}   # scope(ip|global) -> 计数

    # ---- 会话 ----
    def issue(self, remote: str = "") -> tuple[str, dict[str, Any]]:
        """签发**新** token（防会话固定）；超上限踢最旧。返回 (token 明文, 记录副本)。"""
        token = secrets.token_urlsafe(32)
        fp = token_fp(token)[:16]
        now = self._now()
        rec = {"token_fp": fp, "created_at": now, "last_seen_at": now,
               "expires_at": now + self._absolute_s, "remote": remote}
        self._sessions[fp] = rec
        while len(self._sessions) > self._max_sessions:
            oldest = min(self._sessions, key=lambda k: self._sessions[k]["created_at"])
            del self._sessions[oldest]
        return token, dict(rec)

    def validate(self, token: str) -> dict[str, Any] | None:
        """校验并**滑动续期**（命中即刷新 last_seen_at）；过期即删，返回记录副本或 None。"""
        if not token:
            return None
        fp = token_fp(token)[:16]
        rec = self._sessions.get(fp)
        if rec is None:
            return None
        now = self._now()
        if now >= rec["expires_at"] or (now - rec["last_seen_at"]) >= self._idle_s:
            del self._sessions[fp]
            return None
        rec["last_seen_at"] = now
        return dict(rec)

    def effective_expires_at(self, rec: dict[str, Any]) -> float:
        """给客户端看的过期时刻 = min(绝对过期, 最近访问 + 空闲窗口)。"""
        return min(rec["expires_at"], rec["last_seen_at"] + self._idle_s)

    def revoke(self, token: str) -> bool:
        """删除会话（登出必须真失效）。返回是否确有会话被删。"""
        if not token:
            return False
        return self._sessions.pop(token_fp(token)[:16], None) is not None

    def count(self) -> int:
        return len(self._sessions)

    # ---- 防暴力破解（per-IP + 全局双维度）----
    def _scopes(self, ip: str) -> tuple[str, ...]:
        return (ip or "-", "global")

    def retry_after(self, ip: str) -> int | None:
        """任一维度仍在锁定 → 返回解锁倒计时秒数（向上取整）；未锁返回 None。"""
        now = self._now()
        waits = [d["until"] - now for d in (self._locks.get(s, {}) for s in self._scopes(ip))
                 if d.get("until", 0.0) > now]
        return max(1, int(max(waits) + 0.999)) if waits else None

    def note_failure(self, ip: str) -> None:
        """记一次失败；连续达阈值即锁（指数翻倍封顶），计数清零重新数。"""
        now = self._now()
        for scope in self._scopes(ip):
            d = self._locks.setdefault(scope, {"fails": 0.0, "locks": 0.0, "until": 0.0})
            d["fails"] += 1
            if d["fails"] >= self._lock_threshold:
                d["locks"] += 1
                d["until"] = now + min(self._lock_base_s * (2 ** (d["locks"] - 1)),
                                       self._lock_max_s)
                d["fails"] = 0.0

    def note_success(self, ip: str) -> None:
        """登录成功即清零（双维度）。"""
        for scope in self._scopes(ip):
            self._locks.pop(scope, None)
