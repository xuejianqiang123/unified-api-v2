# 安全说明（门禁误报依据）：准入判定层，无路由定义（rate_limit 不适用）；
# E29 命中是文档串引述的 /login 路由名——登录限流由防爆破锁定落地
# （panel/session.py：连续 5 次失败锁 60s、指数翻倍封顶 15min）。
"""面板路由组准入门（契约 §1.6 分支 3–5 + §2 Host 白名单）。

判定顺序（分支 3–5 共用，先于任何业务路由）：
1. Host 白名单（挡 DNS rebinding 第二跳）：不符 → 404（不泄漏面板存在）；
2. 面板开关 / 凭据配置：panel.enabled=false 或 auth 缺失/格式错 → 503 panel_disabled
   （fail-closed 大声失败，绝不回退默认口令；原因只进启动日志，不回显）；
3. `/login` 公开；`POST /api/panel/login` 公开；
4. `/` 无有效会话 → 302 `/login`；
5. 其余 `/api/panel/*` **只认 cookie `wb2api_panel`**（忽略 Authorization 头），
   无会话 → 401 panel_unauthorized。

Host 白名单实现泛化（登记于契约实现注记）：契约 §2 列 127.0.0.1:8900/localhost:8900，
这里按 cfg.listen 端口派生同构白名单（生产即契约两值），安全性质不变——
精确 Host+端口匹配、非白名单一律 404；否则影子 18000 / E2E 实例的面板全灭。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from python_migration.unified_api.panel.session import COOKIE_NAME, PanelAuth, SessionStore

__all__ = ["PanelState", "build_panel_state", "allowed_hosts_from_listen", "panel_gate"]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SHELL_DEFAULT = Path(__file__).resolve().parent / "index.html"


def allowed_hosts_from_listen(listen: str) -> frozenset[str]:
    """按 listen 端口派生 loopback Host 白名单（契约 §2 的 8900 即此泛化的生产取值）。"""
    host, _, port = str(listen or "").rpartition(":")
    port = port.strip()
    if not port.isdigit():
        port = "8900"
    return frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})


@dataclass
class PanelState:
    """面板路由组共享依赖：凭据 + 会话表 + 审计 + 数据源根 + 壳文件 + Host 白名单。"""
    auth: PanelAuth
    store: SessionStore
    enabled: bool
    disabled_reason: str = ""
    allowed_hosts: frozenset[str] = field(default_factory=frozenset)
    audit: Any = None                       # AuditLog | None（None = 不落审计盘，影子语义）
    base: Path = _REPO_ROOT                 # 五池数据源根（只读聚合用）
    shell_path: Path = _SHELL_DEFAULT


def build_panel_state(cfg: Any, *, audit: Any = None, base: str | Path | None = None,
                      shell_path: str | Path | None = None,
                      now: Callable[[], float] | None = None,
                      store: SessionStore | None = None,
                      allowed_hosts: frozenset[str] | None = None) -> PanelState:
    """从 cfg.panel 解析面板依赖。配置异常 → enabled=False（fail-closed，路由组整体 503）。

    cfg.panel.enabled 严格 bool：缺省视为启用；出现非 bool 值按配置错误 fail-closed
    （契约 §8.10 配置错大声失败，绝不生成默认口令顶上）。
    """
    panel = getattr(cfg, "panel", None)
    panel = panel if isinstance(panel, dict) else {}
    enabled, reason = True, ""
    raw_en = panel.get("enabled", True)
    if raw_en is False:
        enabled, reason = False, "panel.enabled=false"
    elif not isinstance(raw_en, bool):
        enabled, reason = False, "panel.enabled 非 bool（配置错误）"
    auth = PanelAuth.parse(panel.get("auth"))
    if not auth.enabled and enabled:
        reason = auth.reason
    # 会话持久化（2026-12-07 长期会话）：落 <root>/data/panel_sessions.json，
    # 服务重启不掉登录。测试传 base=tmp_path 天然隔离；显式 store= 时尊重注入不落盘。
    root = Path(base) if base is not None else _REPO_ROOT
    persist = str(root / "data" / "panel_sessions.json")
    return PanelState(
        auth=auth, store=store or SessionStore(now=now or time.time, persist_path=persist),
        enabled=enabled, disabled_reason=reason,
        allowed_hosts=allowed_hosts or allowed_hosts_from_listen(getattr(cfg, "listen", "")),
        audit=audit, base=root,
        shell_path=Path(shell_path) if shell_path is not None else _SHELL_DEFAULT,
    )


def panel_gate(state: PanelState) -> Callable[[Request, Callable[[Request], Awaitable[Response]]], Awaitable[Response]]:
    """构造 withAuth 分支 3–5 的准入函数：(req, call_next) → Response。"""

    async def gate(req: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        host = req.headers.get("host", "").strip().lower()
        if host not in state.allowed_hosts:
            return JSONResponse(status_code=404, content={
                "ok": False, "error": {"code": "endpoint_not_found", "message": "not found"}})
        if not state.enabled or not state.auth.enabled:
            return JSONResponse(status_code=503, content={
                "ok": False, "error": {"code": "panel_disabled",
                                       "message": "面板未启用或配置无效"}})
        path = req.url.path
        if path == "/login" or path == "/api/panel/login":
            return await call_next(req)
        rec = state.store.validate(req.cookies.get(COOKIE_NAME, ""))
        if rec is None:
            if path == "/":
                return RedirectResponse("/login", status_code=302)
            return JSONResponse(status_code=401, content={
                "ok": False, "error": {"code": "panel_unauthorized",
                                       "message": "未登录或会话已过期"}})
        req.state.panel_rec = rec
        return await call_next(req)

    return gate
