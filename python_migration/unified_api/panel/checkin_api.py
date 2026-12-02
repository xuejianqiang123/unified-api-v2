"""旧面板批6：签到类端点（按 team-lead 逐条红线裁定，纯 Python）。

C5 GET /api/panel/checkin（只读）→ 真做：从 data/checkin.json + usage_stats 现有派生，
  只回状态字段，不触发任何写。
A9 POST /api/panel/trae/checkin/{id} → trae 侧有 POST /api/checkin/account/{id}
  （main.py:15428）→ 照批3 转发壳（status/body 保真、trae 单写者、面板不直签）。
B12 POST /api/panel/codearts/checkin → 诚实 503 checkin_unavailable（写签到+当天资格，
  用户禁盲写）；注入式 codearts_checkin_fn 缝 + 协议单测，生产不注入。
C6 POST /api/panel/checkin → 诚实 503 checkin_unavailable（710010702 未根治，
  网关签到未启用，sidecar /checkin 本批不接），绝不真实写。

本批不触发任何真实签到写请求（单测全 FakeTransport/注入）；不碰 relay.json、明文不落
日志、零三方、单文件≤300。cookie session 鉴权在门层 withAuth 的 authenticate 覆盖
（E08 误报）；本模块 C5 只读 + B12/C6 恒 503 无写，A9 仅转发 trae 侧签到（非网关直签），
无本站登录/短信/支付面、rate_limit 由门层与 trae provider 负责（E29 路径名误触）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel.envelope import err, ok

__all__ = ["build_checkin_router"]

TraeAdmin = Callable[[str, str, bytes], tuple[int, bytes]]
_NO_WRITE = "签到请走真实客户端/IDE（网关不盲写消耗签到资格）"
_NO_GATEWAY = "网关签到未启用（710010702 未根治），请使用真实客户端签到"


def build_checkin_router(*, base: Path,
                         trae_admin: TraeAdmin | None = None,
                         trae_enabled: bool = True,
                         codearts_checkin_fn: Callable[[str], Any] | None = None) -> APIRouter:
    router = APIRouter()
    checkin_path = Path(base) / "data" / "checkin.json"

    @router.get("/api/panel/checkin")
    async def checkin_status() -> JSONResponse:
        # 纯只读：从落盘流水派生状态，绝不调用任何签到动作
        records: list[dict[str, Any]] = []
        try:
            doc = json.loads(checkin_path.read_bytes())
            raw = doc.get("records") if isinstance(doc, dict) else None
            records = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
        except Exception:
            records = []
        checkins = [{"started_at": r.get("started_at"), "finished_at": r.get("finished_at"),
                     "total": r.get("total"), "ok": r.get("ok"),
                     "already": r.get("already"), "fail": r.get("fail"),
                     "results": r.get("results", [])}
                    for r in records]
        return ok({"workbuddy": {"next": None, "checkins": checkins},
                   "doubao": {"enabled": False, "hour": 9, "results": []},
                   "doubao_log": {"records": []}})

    @router.post("/api/panel/trae/checkin/{account_id}")
    async def trae_checkin(account_id: str) -> JSONResponse:
        if not trae_enabled or trae_admin is None:
            return err(503, "provider_unavailable", "trae provider 未启用：检查 providers.trae.enabled")
        # account_id 防穿越（只作路径段）
        if (not account_id or "/" in account_id or "\\" in account_id
                or ".." in account_id or len(account_id) > 128):
            return err(400, "bad_request", "account_id 非法")
        status, raw = trae_admin("POST", f"/api/checkin/account/{account_id}", b"")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = raw.decode("utf-8", "replace")
        return JSONResponse(status_code=status,
                            content=parsed if isinstance(parsed, (dict, list)) else {"data": parsed})

    @router.post("/api/panel/codearts/checkin")
    async def codearts_checkin() -> JSONResponse:
        # 注入缝（仅测试/未来显式接线）：生产不注入 → 恒 503，不盲写
        if codearts_checkin_fn is None:
            return err(503, "checkin_unavailable", _NO_WRITE)
        try:
            result = codearts_checkin_fn("codearts")
        except Exception as exc:
            return err(502, "checkin_error", str(exc))
        return ok(result if isinstance(result, dict) else {"result": result})

    @router.post("/api/panel/checkin")
    async def gateway_checkin() -> JSONResponse:
        # 710010702 未根治的链路：恒 503，绝不触发真实签到写
        return err(503, "checkin_unavailable", _NO_GATEWAY)

    return router
