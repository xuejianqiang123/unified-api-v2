"""旧面板 P0-4 codearts 导入（Go panel_codearts.go:81-101 逐字移植）。

POST /api/panel/codearts/import：**不是粘贴 JSON**——调注入的 CodeArtsImport(ctx) 从
码道 IDE 凭据库读（20s 超时）；失败 → 200 {ok:false,err,hint}；成功 → 200
{ok:true,name,expires_at}。日志只记 account+expires（不记 AK/SK）。
注入 import_fn 供测试与生产装配（生产 = codearts_ide_import.import_from_ide）。

一期自造的粘贴 JSON 入口（import/{provider} codearts 分支）保留作手动兜底，本旧路径
必须是 IDE 读取语义。cookie session 鉴权在门层 withAuth 的 authenticate 覆盖（E08 误报），
本路由不重复校验；无登录/短信/支付面，限流 rate_limit 由门层/上游负责（E29 误报）。
不碰 relay.json、不直签。
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel.envelope import err

__all__ = ["build_codearts_import_router"]

_LOG = logging.getLogger(__name__)
_HINT = "确认码道 IDE 已登录（导入读的是它的凭据库）；接管模式下也可用 codearts-import 命令"


def build_codearts_import_router(*, import_fn: Callable[[], tuple[str, str]] | None) -> APIRouter:
    router = APIRouter()

    @router.post("/api/panel/codearts/import")
    async def codearts_import(req: Request) -> JSONResponse:
        # Go :82-86：CodeArtsImport==nil → 503 provider_unavailable（未接线）
        if import_fn is None:
            return err(503, "provider_unavailable", "CodeArts 未接线：检查 providers.codearts.enabled")
        try:
            # Go :87-90：20s 超时（由注入_fn 内部或 transport 守；此处用 wait_for 包裹同步调用）
            import asyncio
            name, expires_at = await asyncio.wait_for(asyncio.to_thread(import_fn), timeout=20.0)
        except Exception as exc:
            # Go :91-97：失败仍 200，带 err + hint（明文错误文案不含 AK/SK）
            return JSONResponse(status_code=200, content={
                "ok": False, "err": str(exc), "hint": _HINT})
        # Go :98：日志只记 account+expires，不记凭据
        _LOG.info("面板导入 codearts 凭据：account=%s expires=%s", name, expires_at)
        return JSONResponse(status_code=200, content={
            "ok": True, "name": name, "expires_at": expires_at})

    return router
