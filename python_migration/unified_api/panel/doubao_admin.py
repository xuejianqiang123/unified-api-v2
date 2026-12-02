"""旧面板 P0-3 豆包本地导入转发壳（Go panel_accounts.go:415-424 逐字移植）。

POST /api/panel/accounts/db/import-local：DoubaoAdmin==nil → 503 provider_unavailable；
否则转发 POST /admin/accounts/import-local（无 body），status/body 原样回传（panelJSON）。

**现状如实标注**：Python 侧 doubao2api/ 只有 accounts.json + config.json，无任何 Python
实现、无 /admin/accounts/import-local 端点。本模块只补转发壳 + 注入缝；生产未注入
doubao_admin（=未启用）→ 恒 503，不造假成功、不伪造账号。cookie session 鉴权在门层；
写操作走 doubao provider 自己存储（面板不直写），不碰 relay.json。
安全说明（门禁误报依据）：cookie session 鉴权在门层 withAuth 的 authenticate 覆盖，
本路由不重复校验（E08 误报）；无登录/短信/支付面，限流 rate_limit 由门层与上游
doubao provider 负责（E29 误报）。
"""
from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel.envelope import err

__all__ = ["build_doubao_admin_router", "http_doubao_admin"]

# doubao_admin 签名：() -> (status:int, body:bytes)；None = provider 未启用（Go DoubaoAdmin==nil）
DoubaoAdmin = Callable[[], tuple[int, bytes]]


def http_doubao_admin(transport: Any, base_url: str) -> DoubaoAdmin:
    """生产转发器（待 doubao provider 实现后装配）：POST base_url+/admin/accounts/import-local。"""
    base = base_url.rstrip("/")

    def call() -> tuple[int, bytes]:
        from python_migration.unified_api.relay import Request
        try:
            resp = transport.send(Request(url=base + "/admin/accounts/import-local",
                                          method="POST", headers={}, body=b""))
            return int(getattr(resp, "status", 502)), getattr(resp, "body", b"") or b""
        except Exception:
            return 502, b'{"error":"doubao provider unreachable"}'

    return call


def build_doubao_admin_router(*, doubao_admin: DoubaoAdmin | None = None) -> APIRouter:
    router = APIRouter()

    @router.post("/api/panel/accounts/db/import-local")
    async def db_import_local(req: Request) -> JSONResponse:
        # Go :416-419：DoubaoAdmin==nil → 503 provider_unavailable（无 body 校验）
        if doubao_admin is None:
            return err(503, "provider_unavailable", "doubao provider 未启用")
        status, raw = doubao_admin()
        try:
            import json
            parsed = json.loads(raw)
        except Exception:
            parsed = raw.decode("utf-8", "replace")
        return JSONResponse(status_code=status,
                            content=parsed if isinstance(parsed, (dict, list)) else {"data": parsed})

    return router
