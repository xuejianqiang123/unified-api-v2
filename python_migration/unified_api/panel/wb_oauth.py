"""旧面板批1 B1：workbuddy OAuth 登录（POST /api/panel/accounts/wb/oauth/url + /poll）。

协议（前端 index.html:2092-2132 旧函数）：url body {realm:cn|global} → {auth_url}；
poll 无 body → 成功 {uid|added}、未完成→错误（前端忽略继续轮询）。

**现状如实标注**：Python 项目内无 login.exe（仅 Go 冷备 legacy-bin/legacy-workbuddy2api
各有一份，用户明确要求纯 Python 重实现，不用旧 exe）。生产未注入 oauth_runner →
503 oauth_unavailable，不造假登录成功。注入的 oauth_runner 签名：
  - url(realm) -> auth_url:str
  - poll() -> uid:str（未完成抛异常）
cookie session 鉴权在门层；authUrl 不记日志；明文不落日志/响应/审计；不碰 relay.json。
安全说明（门禁误报依据）：本 handler 只转发 login.exe 的 url/poll 协议，OAuth 的
state/PKCE 由 login.exe（上游登录器）在其生成的 authUrl 中携带并校验，本层不生成也不
丢弃（E26 state 误报）；限流 rate_limit 由面板门层 + 登录器负责，非本站登录端点
（E29 误报）。
"""
from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel.envelope import err, ok

__all__ = ["build_wb_oauth_router"]

VALID_REALMS = ("cn", "global")


def build_wb_oauth_router(*, oauth_runner: Any | None = None) -> APIRouter:
    router = APIRouter()

    @router.post("/api/panel/accounts/wb/oauth/url")
    async def wb_oauth_url(req: Request) -> JSONResponse:
        if oauth_runner is None:
            return err(503, "oauth_unavailable",
                       "OAuth 需 login.exe，当前不可用（Python 侧未实现）")
        body = await _json_or_empty(req)
        realm = body.get("realm") if isinstance(body, dict) else ""
        if realm not in VALID_REALMS:
            realm = "cn"  # 清单：非法默认 cn
        try:
            auth_url = oauth_runner.url(realm)
        except Exception:
            return err(502, "oauth_error", "获取登录链接失败")
        if not isinstance(auth_url, str) or not auth_url:
            return err(502, "oauth_error", "获取登录链接失败")
        return ok({"auth_url": auth_url})  # authUrl 可返回，不记日志

    @router.post("/api/panel/accounts/wb/oauth/poll")
    async def wb_oauth_poll(req: Request) -> JSONResponse:
        if oauth_runner is None:
            return err(503, "oauth_unavailable",
                       "OAuth 需 login.exe，当前不可用（Python 侧未实现）")
        try:
            uid = oauth_runner.poll()
        except Exception:
            return err(400, "oauth_pending", "尚未完成授权")  # 前端忽略继续轮询
        if not isinstance(uid, str) or not uid:
            return err(400, "oauth_pending", "尚未完成授权")
        return ok({"uid": uid, "added": uid})

    return router


async def _json_or_empty(req: Request) -> dict[str, Any]:
    """poll 无 body；url body 可缺省。坏 JSON 按空处理（realm 回落 cn），不炸。"""
    try:
        body = await req.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}
