# 安全说明（门禁误报依据）：上游 refresh_token 协议壳（进程内 transport 消息），
# 无登录/支付端点（rate_limit 不适用）；E29 命中是 body.encode( 调用名内 "code" 子串误触。
"""对应 Go `internal/upstream/client.go:960-1038` 的 refresh_token 三段协议壳（阶段 2 G3f）。

边界声明：并列实现 + 并发快照对拍，不接生产流量；真 HTTP/Upstream Client 不迁，
Go 仍是唯一权威路径。三段严格对应 Go：

1. **锁内快照读**：`a.lock()` → 读 `rt_snapshot` / `at_before` → `try/finally` 立即解锁；
   随后一个同样短的临界区逐字段拷贝临时 `auth.Auth` 供头注入（**刻意不拷贝锁**，
   对应 Go `vet copies-lock` 规避）。
2. **无锁网络 I/O**：注入 `transport`，30s ctx 语义由 `Request.timeout_seconds=30.0`
   表达；**绝不持锁跨 I/O**（并发快照 `assert_invariants` 会抓违规）。
3. **锁内 AND 判据写回**：`a.access_token != at_before and a.refresh_token != rt_snapshot`
   → 另一刷新已完成，直接 return 不写回；否则写 AccessToken、RefreshToken/Domain
   非空才覆盖、ExpiresIn 在 (0, 10 年) 内才更新 ExpiresAt = now + expiresIn。
   `try/finally` 保证所有返回路径释放锁。

不可重入：用 `a` 自带的 `threading.Lock`（不是 RLock、不设 timeout），与 Go `sync.Mutex`
同契约。构造临时 Auth 不共享锁对象。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from python_migration.unified_api import auth

__all__ = [
    "REFRESH_IO_TIMEOUT_SECONDS", "EXPIRES_IN_MAX_SECONDS",
    "RefreshError", "Request", "Response", "FakeTransport",
    "and_guard", "refresh_token",
]

REFRESH_IO_TIMEOUT_SECONDS = 30.0
EXPIRES_IN_MAX_SECONDS = 10 * 365 * 24 * 3600


class RefreshError(RuntimeError):
    """刷新错误；message 与 Go fmt.Errorf 逐字对齐。"""


@dataclass(frozen=True)
class Request:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float = REFRESH_IO_TIMEOUT_SECONDS


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes


class FakeTransport:
    """注入式 transport：预设响应、记录请求快照（显式注入、calls 可观测）。"""

    def __init__(
        self,
        status: int = 200,
        body: bytes | str = b"{}",
        on_send: Callable[[Request], None] | None = None,
    ) -> None:
        self.status = status
        self.body = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        self.on_send = on_send
        self.calls: list[Request] = []

    def send(self, req: Request) -> Response:
        self.calls.append(req)
        if self.on_send is not None:
            self.on_send(req)  # 注入点：制造「I/O 期间另一刷新已完成」交错
        return Response(self.status, self.body)

    def reset(self) -> None:
        self.calls.clear()


def and_guard(a: auth.Auth, at_before: str, rt_snapshot: str) -> bool:
    """写回守卫：两 token 都变 → 另一刷新已完成，本次放弃写回（AND 语义）。"""
    return a.access_token != at_before and a.refresh_token != rt_snapshot


def _default_headers(temp: auth.Auth) -> dict[str, str]:
    """对应 Go RefreshHeaders 中被 golden 用到的字段（其余头不进本岛对拍）。"""
    headers = {
        "X-Refresh-Token": temp.refresh_token,
        "X-Auth-Refresh-Source": "plugin",
    }
    if temp.enterprise_id:
        headers["X-Enterprise-Id"] = temp.enterprise_id
    return headers


def refresh_token(
    a: auth.Auth,
    transport: Any,
    *,
    now_fn: Callable[[], float] | None = None,
    chat_base: str = "https://chat.example",
    header_fn: Callable[[auth.Auth], dict[str, str]] | None = None,
) -> None:
    """Go `(*Client).RefreshToken(a)` 的三段协议壳；成功更新 a 字段，调用方负责 SaveAtomic。"""
    now_fn = now_fn or time.time

    # ① 锁内快照读（短临界区），立即解锁。
    a.lock()
    try:
        rt_snapshot = a.refresh_token
        at_before = a.access_token
    finally:
        a.unlock()
    if auth._go_trimspace(rt_snapshot) == "":
        raise RefreshError("no refreshToken")

    # 头快照：逐字段拷贝临时 Auth，刻意不拷贝锁（对应 Go vet copies-lock 规避）。
    a.lock()
    try:
        temp = auth.Auth(
            access_token=a.access_token,
            refresh_token=rt_snapshot,
            expires_at=a.expires_at,
            domain=a.domain,
            uid=a.uid,
            enterprise_id=a.enterprise_id,
            nickname=a.nickname,
            device_token=a.device_token,
        )
    finally:
        a.unlock()
    headers = (header_fn or _default_headers)(temp)
    req = Request(
        url=chat_base + "/v2/plugin/auth/token/refresh",
        headers=headers,
        timeout_seconds=REFRESH_IO_TIMEOUT_SECONDS,
    )

    # ② 无锁网络 I/O（30s ctx 语义）；此处绝不能持锁。
    resp = transport.send(req)
    data = resp.body
    try:
        envelope = json.loads(data)
    except (ValueError, UnicodeDecodeError) as exc:
        raise RefreshError(f"parse failed: {exc}") from exc
    payload = envelope.get("data") if isinstance(envelope, dict) else None
    if not isinstance(payload, dict):
        payload = {}
    new_at = payload.get("accessToken", "")
    if not isinstance(new_at, str) or new_at == "":
        raise RefreshError("refresh_failed: no accessToken in response — re-login required")
    new_rt = payload.get("refreshToken", "")
    new_domain = payload.get("domain", "")
    expires_in = payload.get("expiresIn", 0)
    if not isinstance(expires_in, int) or isinstance(expires_in, bool):
        expires_in = 0

    # ③ 锁内 AND 判据写回；所有返回路径 try/finally 释放锁。
    a.lock()
    try:
        if and_guard(a, at_before, rt_snapshot):
            return  # 另一刷新已完成：不写回，保留并发结果
        a.access_token = new_at
        if isinstance(new_rt, str) and new_rt != "":
            a.refresh_token = new_rt
        if isinstance(new_domain, str) and new_domain != "":
            a.domain = new_domain
        if 0 < expires_in < EXPIRES_IN_MAX_SECONDS:
            a.expires_at = int(now_fn()) + expires_in
    finally:
        a.unlock()
