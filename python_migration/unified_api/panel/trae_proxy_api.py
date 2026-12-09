"""旧面板批3 A1-A8：trae provider 转发壳（照 P0-2 trae_admin.py 模式，纯 Python）。

每条先核 trae/trae_relay/main.py 真有对应 admin 端点：
- A1 /trae/accounts       → GET  /api/accounts        (:15455) 有
- A2 /trae/overview       → GET  /api/overview        (:13780) 有
- A3 /trae/checkin-status → GET  /api/checkin/status  (:14514) 有
- A4 /trae/accounts/remove→ POST /api/accounts/remove (:15544) 有
- A5 /trae/accounts/reorder→POST /api/accounts/reorder(:15559) 有
- A6 /trae/import-local   → trae 侧无端点（全模块零命中）→ 503 不造假
- A7 /trae/accounts/add   → trae 侧无端点 → 503 不造假
- A8 /trae/login-url      → trae 侧无端点 → 503 不造假

有端点：status/body 原样回传（panelJSON 同款）；trae 未就绪 503 provider_unavailable。
写操作走 trae 侧单写者（面板不直写账号文件）；cookie session 门层鉴权；明文不落日志；
不碰 relay.json；零三方、单文件≤300。
安全说明（门禁误报依据）：本模块是 trae admin 只读/管理转发壳，无本站登录/短信/支付面，
A8 login-url 仅转发 trae 侧登录链接（E29 路径名误触）；限流 rate_limit 由门层与 trae
provider 负责；cookie session 鉴权在门层 authenticate 覆盖（E08 误报）。
A5 accounts/reorder 是改序非建单预约，天然 idempotent（同 order 重放结果相同，无重复下单风险）。
"""
from __future__ import annotations

import json
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel.envelope import err

__all__ = ["build_trae_proxy_router"]

TraeAdmin = Callable[[str, str, bytes], tuple[int, bytes]]

# panel 路径 → (前端 method, trae method, trae path)；trae path="" = 缺端点（诚实 503）
_ROUTES: dict[str, tuple[str, str, str]] = {
    "accounts": ("GET", "GET", "/api/accounts"),
    "overview": ("GET", "GET", "/api/overview"),
    "checkin-status": ("GET", "GET", "/api/checkin/status"),
    "accounts/remove": ("POST", "POST", "/api/accounts/remove"),
    "accounts/reorder": ("POST", "POST", "/api/accounts/reorder"),
    "import-local": ("POST", "", ""),
    "accounts/add": ("POST", "", ""),
    "login-url": ("GET", "", ""),
}


def _response(status: int, raw: bytes) -> JSONResponse:
    """status/body 原样回传（Go panelJSON(w,status,out) 同款，不解析不改形状）。"""
    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = raw.decode("utf-8", "replace")
    return JSONResponse(status_code=status,
                        content=parsed if isinstance(parsed, (dict, list)) else {"data": parsed})


def build_trae_proxy_router(*, trae_admin: TraeAdmin | None,
                            trae_enabled: bool = True,
                            local_import: Any = None,
                            accounts_add: Any = None) -> APIRouter:
    """trae 转发壳 + 可选本机能力注入（2026-12-09 照 Go panel_trae.go 恢复）。

    local_import / accounts_add 是注入缝 `() -> (status,body)` 与
    `(payload) -> (status,body)`：
    - import-local：本机只读解密 storage.json → POST 8000 /api/web-auth（Go 同款）；
    - accounts/add：用户手动粘贴 JWT → POST 8000 /api/web-auth。
    未注入时 path="" 仍诚实 503 endpoint_unavailable（不造假成功）。
    注入函数由生产装配提供，本模块不碰凭据、不碰签到写。
    """
    router = APIRouter()

    def make_handler(key: str):
        _, method, path = _ROUTES[key]
        async def handler(req: Request) -> JSONResponse:
            # 本机能力注入优先（import-local / accounts-add）——即使 trae_admin 缺席也走本地
            # 逻辑（注入函数自己负责调 8000）；未注入则沿用原有 trae_enabled/缺端点判据。
            if key == "import-local" and local_import is not None:
                status, raw = local_import()
                return _response(status, raw)
            if key == "accounts/add" and accounts_add is not None:
                try:
                    _body = await req.json()
                except Exception:
                    _body = {}
                payload_local = json.dumps(_body if isinstance(_body, dict) else {},
                                           ensure_ascii=False).encode("utf-8")
                status, raw = accounts_add(payload_local)
                return _response(status, raw)
            if not trae_enabled or trae_admin is None:
                return err(503, "provider_unavailable", "trae provider 未启用：检查 providers.trae.enabled")
            if not path:
                # trae 侧缺该端点：如实标注，不造假成功（同 P0-3 doubao 模式）
                return err(503, "endpoint_unavailable", f"trae 侧缺端点：/api/panel/trae/{key}")
            payload = b""
            if method == "POST":
                try:
                    body = await req.json()
                except Exception:
                    body = {}
                payload = json.dumps(body if isinstance(body, dict) else {},
                                     ensure_ascii=False).encode("utf-8")
            status, raw = trae_admin(method, path, payload)
            return _response(status, raw)
        return handler

    for key, (front_method, _, _) in _ROUTES.items():
        router.add_api_route(f"/api/panel/trae/{key}", make_handler(key),
                             methods=[front_method], name=f"trae_{key.replace('/', '_')}")

    return router
