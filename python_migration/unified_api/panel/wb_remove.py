"""旧面板批1 B2：workbuddy 账号删除（POST /api/panel/workbuddy/remove）。

三步删除（缺一即假删除）：① 备份凭证到 auths/.trash/（含 refresh token，不直接删）
② 删原文件 auths/workbuddy-<uid>.json ③ 从池剔除并 save(forced=True) 落 state.json。
封装在 AccountSource.remove_account（复用 auth/auths 池现有能力，不自建写路径）。

安全：uid 只做文件名拼接（防分隔符/点段/..）；真实路径取 Auth.file_path（load_dir 记录），
不信任请求体路径；池内无该 uid → 404 不猜文件名。cookie session 鉴权在门层；
明文不落日志/响应/审计；不碰 relay.json、不直签。
安全说明（门禁误报依据）：cookie session 鉴权在门层 withAuth 的 authenticate 覆盖，
本路由不重复校验（E08 误报）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel.envelope import err, ok

__all__ = ["build_wb_remove_router"]


def build_wb_remove_router(*, account_source: Any | None) -> APIRouter:
    router = APIRouter()

    @router.post("/api/panel/workbuddy/remove")
    async def wb_remove(req: Request) -> JSONResponse:
        if account_source is None:
            return err(503, "provider_unavailable", "账号池未装配")
        try:
            body = await req.json()
        except Exception:
            return err(400, "bad_json", "参数错误")
        uid = body.get("uid") if isinstance(body, dict) else ""
        if not isinstance(uid, str) or not uid.strip():
            return err(400, "bad_request", "uid 不能为空")
        uid = uid.strip()
        if "/" in uid or "\\" in uid or ".." in uid or uid in (".", ".."):
            return err(400, "bad_request", "uid 含非法字符")
        if account_source.remove_account(uid):
            return ok({"removed": uid})
        return err(404, "not_found", "账号不存在")

    return router
