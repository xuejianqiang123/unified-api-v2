"""面板路由组（契约 §1.3 M1 六条路由）：登录/登出/会话自检/五池聚合 + SPA 壳。

挂载（契约 §1.5）：prod_gateway.build_prod_app 末尾
``app.include_router(build_panel_router(state))``；准入判定在 withAuth 分支 3–5
（panel.gate），路由处理器假定会话已过期校验（req.state.panel_rec 由门注入）。

统一信封（契约 §1.1）：成功 ``{"ok":true,"data":{...}}``；
失败 ``{"ok":false,"error":{"code","message"}}``——仅 login_locked 按 §1.2 原文
附加 ``data.retry_after_seconds``，其余失败无 data 槽。
凭据/明文 token 绝不进响应与审计（security-baseline 日志脱敏）。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from python_migration.unified_api import prod_dispatch
from python_migration.unified_api.panel import views
from python_migration.unified_api.panel.envelope import (
    audit_write as _audit, err as _err, iso_ts as _iso, ok as _ok,
)
from python_migration.unified_api.panel.gate import PanelState
from python_migration.unified_api.panel.session import COOKIE_NAME, token_fp

__all__ = ["build_panel_router"]

_log = logging.getLogger(__name__)

# Cookie 会话（契约 表二）：长期有效（10 年量级，本地部署免频繁重登，2026-12-07），
# 以服务端会话表（可落盘持久）为准；浏览器侧 Max-Age 只是清理兜底。
_COOKIE_MAX_AGE = 10 * 365 * 24 * 3600

# G5 构建版本 stamp（对齐 Go panel.go panelBuildStamp 同款「渲染期替换占位」机制）：
# index.html 右上角 pill {{PANEL_BUILD}} 由 shell() 渲染替换为本值，运维据此判断
# 加载到的是否最新页面。值=当前面板构建真值（Python 面板 Phase4 里程碑），不照抄
# Go r51 时代的 stamp——那是 Go 构建的版本事实，抄过来就是假宣称。
PANEL_BUILD_STAMP = "面板 Phase4 · 2026-12-03 · H5回放(六池/行内操作/接入页/签到流水)"


def build_panel_router(state: PanelState) -> APIRouter:
    """构造面板路由组。state = panel.gate.build_panel_state(...)（与 withAuth 共享）。"""
    router = APIRouter()

    # 安全说明（门禁误报依据）：登录为公开端点但有防暴力破解锁定（per-IP+全局、
    # 5 次锁 60s 指数翻倍封顶 15min，契约 表二），rate_limit 由该锁定落地、非无限流裸奔；其余路由鉴权 authenticate
    # 由挂载层 withAuth 分支 5 统一覆盖（/api/panel/* 只认 cookie 会话）。
    @router.post("/api/panel/login")
    async def login(req: Request) -> JSONResponse:
        remote = req.client.host if req.client else ""
        try:
            body = await req.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            return _err(400, "invalid_request", "请求体须为 JSON 对象")
        username = body.get("username")
        password = body.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            return _err(400, "invalid_request", "字段缺失或类型错误：username/password 须为字符串")
        wait = state.store.retry_after(remote)
        if wait is not None:
            _audit(state, action="panel.login", target=username, status=429,
                   remote=remote, key="")
            # 契约 v1.1：data.retry_after_seconds 为准，另补标准 Retry-After 头同值
            resp = _err(429, "login_locked", "登录尝试过于频繁，请稍后再试",
                        data={"retry_after_seconds": wait})
            resp.headers["Retry-After"] = str(wait)
            return resp
        if not state.auth.check(username, password):
            state.store.note_failure(remote)
            _audit(state, action="panel.login", target=username, status=401,
                   remote=remote, key="")
            return _err(401, "invalid_credentials", "用户名或密码错误")
        state.store.note_success(remote)
        token, rec = state.store.issue(remote)
        _audit(state, action="panel.login", target=username, status=200,
               remote=remote, key=token_fp(token)[:8])
        resp = _ok({"expires_at": _iso(state.store.effective_expires_at(rec))})
        resp.set_cookie(COOKIE_NAME, token, max_age=_COOKIE_MAX_AGE, path="/",
                        httponly=True, samesite="strict", secure=False)
        return resp

    @router.post("/api/panel/logout")
    async def logout(req: Request) -> JSONResponse:
        remote = req.client.host if req.client else ""
        token = req.cookies.get(COOKIE_NAME, "")
        state.store.revoke(token)  # 登出必须真失效（security-baseline）
        _audit(state, action="panel.logout", target=state.auth.username, status=200,
               remote=remote, key=token_fp(token)[:8] if token else "")
        resp = _ok({"revoked": True})
        resp.delete_cookie(COOKIE_NAME, path="/")
        return resp

    @router.get("/api/panel/session")
    async def session_info(req: Request) -> JSONResponse:
        rec = req.state.panel_rec
        return _ok({"username": state.auth.username,
                    "expires_at": _iso(state.store.effective_expires_at(rec))})

    @router.get("/api/panel/accounts")
    async def accounts() -> JSONResponse:
        # 五池只读聚合：任何单池失败已在 views 内逐池兜底（exists:false），
        # 此处再兜一层未归一化异常——出现即登记（打日志），不允许吞（契约 §1.2）。
        try:
            # 同步 I/O 放线程，不阻塞事件循环（aggregate 读 5 池 JSON + codearts 解密
            # + workbuddy 目录扫描，是刷新页面「好几秒才出结果」的主因）。
            import anyio
            data = await anyio.to_thread.run_sync(lambda: views.aggregate(state.base))
            # dispatch_wired 接线真值（契约修订 v1.7.2，只增不改）：单一事实源 =
            # prod_dispatch.DISPATCH_WIRED（禁止此处硬编码副本）；既有字段形状不动。
            data["dispatch_wired"] = dict(prod_dispatch.DISPATCH_WIRED)
            return _ok(data)
        except Exception:
            _log.exception("panel accounts aggregation failed")
            return _err(500, "internal_error", "服务器内部错误")

    @router.get("/login")
    @router.get("/")
    async def shell() -> Response:
        p = state.shell_path
        if p is None or not p.is_file():
            # 前端单页未就位：回占位说明，不崩、不自己写页面。
            return _err(404, "endpoint_not_found", "面板单页尚未就位：panel/index.html 未找到")
        # G5 渲染复原（Go panel.go:39 bytes.ReplaceAll 同款）：{{PANEL_BUILD}} 占位
        # 替换为构建 stamp 真值后输出；pill 保留（样式零改动，只在渲染层替换占位）。
        html = p.read_text(encoding="utf-8").replace("{{PANEL_BUILD}}", PANEL_BUILD_STAMP)
        return Response(html, media_type="text/html; charset=utf-8")

    return router
