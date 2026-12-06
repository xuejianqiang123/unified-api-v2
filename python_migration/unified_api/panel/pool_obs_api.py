"""旧面板批2 B6-B9：号池状态 / 选号模式写口 / 活动 / 用量读面（纯 Python）。

B6 GET /api/panel/pool：pool.counts() + workbuddy.accounts=pool.list_status() + selection_mode
只读。accounts 照 Go panel.go:164-167 的 h.cfg.Pool.List() 下发（每行含 credits/
cool_remaining_sec/consecutive_fails），供账号页 WorkBuddy 积分列读面；不造数。
B7 POST /api/panel/pool/mode {mode:priority|weighted}：pool.set_selection_mode 内存态
（前端文案「本次运行生效，重启回配置默认」），不写 config、不碰 relay.json。
B8 GET /api/panel/activity：复用 runtime_api.last5m_summary（activity.jsonl 派生，不重造）。
B9 GET /api/panel/usage：复用 usage_stats.UsageStats.snapshot（L5 账本，不重造数据）；
未注入 usage → 诚实空态（不造零值假账本）。

cookie session 鉴权在门层 withAuth 的 authenticate 覆盖（E08 误报）；明文不落日志；
零三方；单文件≤300。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel import runtime_api
from python_migration.unified_api.panel.envelope import err, ok

__all__ = ["build_pool_obs_router"]

_VALID_MODES = ("priority", "weighted")


def build_pool_obs_router(*, account_source: Any | None, base: Path,
                          usage: Any | None = None) -> APIRouter:
    router = APIRouter()
    activity_path = Path(base) / "data" / "activity.jsonl"

    @router.get("/api/panel/pool")
    async def panel_pool() -> JSONResponse:
        pool = account_source._pool if account_source is not None else None
        if pool is None:
            return ok({"total": 0, "healthy": 0, "cooling": 0, "disabled": 0,
                       "selection_mode": "weighted"})
        data = pool.counts()
        data["selection_mode"] = pool.selection_mode()
        # Go panel.go:164-167：workbuddy.accounts = Pool.List()（每行 credits/冷却/连败），
        # 前端账号页 wbMeta 据此点亮 WorkBuddy 积分列。list_status() 是 Go Pool.List() 的
        # Python 等价（pool.py:816，含 credits/cool_remaining_sec/consecutive_fails）。
        data["workbuddy"] = {"accounts": pool.list_status()}
        return ok(data)

    @router.post("/api/panel/pool/mode")
    async def pool_mode(req: Request) -> JSONResponse:
        try:
            body = await req.json()
        except Exception:
            return err(400, "bad_json", "参数错误")
        mode = body.get("mode") if isinstance(body, dict) else None
        if mode not in _VALID_MODES:
            return err(400, "bad_request", "mode 必须是 priority 或 weighted")
        pool = account_source._pool if account_source is not None else None
        if pool is None:
            return err(503, "provider_unavailable", "账号池未装配")
        pool.set_selection_mode(mode)  # 内存态，重启回配置默认
        return ok({"mode": pool.selection_mode()})

    @router.get("/api/panel/activity")
    async def panel_activity() -> JSONResponse:
        # 同步 I/O 放线程，不阻塞事件循环（last5m_summary 逐行解析 activity.jsonl）。
        import anyio
        return ok(await anyio.to_thread.run_sync(
            lambda: runtime_api.last5m_summary(activity_path)))

    @router.get("/api/panel/usage")
    async def panel_usage() -> JSONResponse:
        if usage is None:
            return ok({"accounts": [], "note": "用量账本未接线"})
        # 同步 I/O 放线程，不阻塞事件循环（snapshot 读盘）。
        import anyio
        return ok(await anyio.to_thread.run_sync(usage.snapshot))

    return router
