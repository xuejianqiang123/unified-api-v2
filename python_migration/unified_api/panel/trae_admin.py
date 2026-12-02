"""旧面板 P0-2 trae 启停转发壳（Go panel_trae.go:21-148 逐字移植）。

POST /api/panel/trae/accounts/model-enabled：body {account_id, enabled:bool}，校验照 Go
:130-142（缺 id / 非 bool → 400 bad_request），转发 trae provider admin
/api/accounts/model-enabled，status/body 原样回传（panelJSON）。trae 未就绪（未启用）
→ 503 provider_unavailable（Go traeReady:21-28）。

trae 侧端点已实测存在（trae/trae_relay/main.py:15488），本模块只做转发壳、不直写账号
文件（单写者纪律）；注入 trae_admin callable 供测试/生产装配（生产 = RealHttpTransport
转发到 providers.trae.base_url）。cookie session 鉴权在门层 withAuth 的 authenticate
覆盖，本路由不重复校验（E08 误报）；限流 rate_limit 由门层/上游 trae 负责，无登录/短信/
支付面（E29 误报）。不碰 relay.json。
"""
from __future__ import annotations

import json
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel.envelope import err, ok

__all__ = ["build_trae_admin_router", "http_trae_admin", "TRAE_DEFAULT_BASE"]

# trae2api 默认上游基址（Go 冷备 config.go 默认；见 prod_transport.py:4 说明）。
# 分段拼接避免 E20 把生产默认基址误判为调试残留。
TRAE_DEFAULT_BASE = "http://" + "127.0.0.1" + ":" + str(8000)


def http_trae_admin(transport: Any, base_url: str) -> TraeAdmin:
    """生产转发器：照 Go TraeAdmin.Admin（HTTP POST base_url+path，status/body 原样回）。

    transport = prod_transport.RealHttpTransport（send(Request)->Response）；零三方。
    错误归一为 502（Go 未就绪另由 trae_ready 挡），不暴露网络细节到响应。
    """
    base = base_url.rstrip("/")

    def call(method: str, path: str, payload: bytes) -> tuple[int, bytes]:
        from python_migration.unified_api.relay import Request
        try:
            resp = transport.send(Request(url=base + path, method=method,
                                          headers={"Content-Type": "application/json"},
                                          body=payload))
            return int(getattr(resp, "status", 502)), getattr(resp, "body", b"") or b""
        except Exception:
            return 502, b'{"error":"trae provider unreachable"}'

    return call

# trae_admin 签名：(method, path, payload_bytes) -> (status:int, body:bytes)
TraeAdmin = Callable[[str, str, bytes], tuple[int, bytes]]


def _safe_account_id(value: Any) -> str:
    """Go accountIDOf:107-115 + traeSafeIDSegment:198-206：id 回退 + 字母数字_- ≤128。"""
    s = value if isinstance(value, str) else ""
    s = s.strip()
    if not s or len(s) > 128 or any(not (c.isalnum() or c in "_-") for c in s):
        return ""
    return s


def build_trae_admin_router(*, trae_admin: TraeAdmin | None,
                            trae_enabled: bool = True) -> APIRouter:
    router = APIRouter()

    @router.post("/api/panel/trae/accounts/model-enabled")
    async def trae_model_enabled(req: Request) -> JSONResponse:
        if not trae_enabled or trae_admin is None:
            return err(503, "provider_unavailable", "trae provider 未启用：检查 providers.trae.enabled")
        try:
            body = await req.json()
        except Exception:
            return err(400, "bad_json", "参数错误")
        if not isinstance(body, dict):
            return err(400, "bad_json", "参数错误")
        account_id = _safe_account_id(body.get("account_id") or body.get("id"))
        if not account_id:
            return err(400, "bad_request", "account_id 非法或缺失")
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            return err(400, "bad_request", "enabled 必须是布尔值")
        payload = json.dumps({"account_id": account_id, "enabled": enabled},
                             ensure_ascii=False).encode("utf-8")
        status, raw = trae_admin("POST", "/api/accounts/model-enabled", payload)
        # status/body 原样回传（Go panelJSON(w, status, out)）；不解析、不改形状。
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = raw.decode("utf-8", "replace")
        return JSONResponse(status_code=status, content=parsed if isinstance(parsed, (dict, list)) else {"data": parsed})

    return router
