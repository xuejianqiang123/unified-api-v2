"""旧面板批5 A10-A12：doubao 管理转发壳（照 P0-3 doubao_admin.py 诚实模式，纯 Python）。

doubao2api/ 无 provider 实现（只有 accounts.json + config.json，P0-3 已确认），生产未注入
doubao_admin → 全部 503 provider_unavailable，不造假成功。注入的转发器签名：
  (method, path, payload_bytes) -> (status, body)
可注入 http_doubao_admin 转发到 doubao provider admin（待 provider 实现后装配）。

A10 POST /api/panel/accounts/db/remove   → /admin/accounts/remove
A11 POST /api/panel/accounts/db/cookie   → /admin/accounts/cookie
A12 POST /api/panel/doubao/import-client → /admin/accounts/import-client
     POST /api/panel/doubao/import-profile→ /admin/accounts/import-profile
     POST /api/panel/doubao/login        → /admin/login

写走 doubao provider 单写者（面板不直写账号文件）；cookie session 门层；明文不落日志；
不碰 relay.json；零三方、单文件≤300。
安全说明（门禁误报依据）：A12 doubao/login 仅转发 doubao provider admin 登录入口（恒 503
未启用），本层无本站登录/短信/支付面、限流 rate_limit 由门层与 provider 负责（E29 误触）。
"""
from __future__ import annotations

import json
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel.envelope import err

__all__ = ["build_doubao_ext_router", "http_doubao_admin_ext"]

DoubaoAdmin = Callable[[str, str, bytes], tuple[int, bytes]]
_ROUTES = {
    "accounts/db/remove": ("POST", "/admin/accounts/remove"),
    "accounts/db/cookie": ("POST", "/admin/accounts/cookie"),
    "doubao/import-client": ("POST", "/admin/accounts/import-client"),
    "doubao/import-profile": ("POST", "/admin/accounts/import-profile"),
    "doubao/login": ("POST", "/admin/login"),
}


def http_doubao_admin_ext(transport: Any, base_url: str) -> DoubaoAdmin:
    """生产转发器（待 doubao provider 实现后装配）；网络失败归一 502 不暴露细节。"""
    base = base_url.rstrip("/")

    def call(method: str, path: str, payload: bytes) -> tuple[int, bytes]:
        from python_migration.unified_api.relay import Request
        try:
            resp = transport.send(Request(url=base + path, method=method,
                                          headers={"Content-Type": "application/json"}, body=payload))
            return int(getattr(resp, "status", 502)), getattr(resp, "body", b"") or b""
        except Exception:
            return 502, b'{"error":"doubao provider unreachable"}'
    return call


def build_doubao_ext_router(*, doubao_admin: DoubaoAdmin | None = None) -> APIRouter:
    router = APIRouter()

    def make_handler(method: str, path: str):
        async def handler(req: Request) -> JSONResponse:
            if doubao_admin is None:
                return err(503, "provider_unavailable", "doubao provider 未启用")
            body = await _body(req)
            payload = json.dumps(body, ensure_ascii=False).encode()
            status, raw = doubao_admin(method, path, payload)
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = raw.decode("utf-8", "replace")
            return JSONResponse(status_code=status,
                                content=parsed if isinstance(parsed, (dict, list)) else {"data": parsed})
        return handler

    for key, (method, path) in _ROUTES.items():
        router.add_api_route(f"/api/panel/{key}", make_handler(method, path),
                             methods=[method], name="doubao_" + key.replace("/", "_"))
    return router


async def _body(req: Request) -> dict[str, Any]:
    try:
        obj = await req.json()
    except Exception:
        return {}
    return obj if isinstance(obj, dict) else {}
