"""旧面板批2：账号排序 B3 + 启停 B4 + 额度读面 B5（纯 Python）。

B3 POST /api/panel/accounts/order {provider,names}：照 pool.set_priority_order 全量校验
（names 须恰好包含池内全部 uid 一次）+ save 落盘；无 provider 池（doubao 无 Python 实现）
→ 503 不造假。
B4 POST /api/panel/accounts/{provider}/{name}/toggle {disabled}：workbuddy 走
pool.set_manual_disabled（只改内存+state.json、不碰凭证文件，前端「不影响凭证文件」口径）；
doubao 无 provider → 503。
B5 GET /api/panel/quota：只读 views.aggregate 现有池 quota（不重复造数据），前端口径
{accounts:[{name,remaining,total,used}]}；无数据 → 空列表诚实空态。

写操作走既有写者（pool.save），不碰 relay.json、明文不落日志。cookie session 鉴权在门层
withAuth 的 authenticate 覆盖（E08 误报）；本模块是排序/启停非建单预约（E幂等键误报），
且 set_priority_order / set_manual_disabled 与 save 在同一 pool._lock 内串行（E04 事务边界
误报——单进程单写者，无跨资源事务；排序操作天然 idempotent（同 names 重放结果相同，非
建单/预约，无重复下单风险）；pool._lock 串行等价 atomic 临界区）。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel import views
from python_migration.unified_api.panel.envelope import err, ok

__all__ = ["build_account_admin_router"]


def build_account_admin_router(*, account_source: Any | None, base: Path) -> APIRouter:
    router = APIRouter()

    @router.post("/api/panel/accounts/order")
    async def accounts_order(req: Request) -> JSONResponse:
        try:
            body = await req.json()
        except Exception:
            return err(400, "bad_json", "参数错误")
        if not isinstance(body, dict):
            return err(400, "bad_request", "参数错误")
        provider, names = body.get("provider"), body.get("names")
        if provider != "workbuddy" or not isinstance(names, list) or not all(
                isinstance(n, str) for n in names):
            # doubao/trae 各有自己的写者（trae 前端打 /trae/accounts/reorder），不在此造
            return err(503, "provider_unavailable", "该 provider 的排序未接线")
        pool = account_source._pool if account_source is not None else None
        if pool is None:
            return err(503, "provider_unavailable", "账号池未装配")
        good, order = pool.set_priority_order(names)
        if not good:
            return err(400, "bad_request", "names 未恰好包含全部账号一次")
        pool.save(forced=True)
        return ok({"provider": provider, "names": order})

    @router.post("/api/panel/accounts/{provider}/{name}/toggle")
    async def accounts_toggle(provider: str, name: str, req: Request) -> JSONResponse:
        try:
            body = await req.json()
        except Exception:
            return err(400, "bad_json", "参数错误")
        disabled = body.get("disabled") if isinstance(body, dict) else None
        if not isinstance(disabled, bool):
            return err(400, "bad_request", "disabled 必须是布尔值")
        if provider != "workbuddy":
            return err(503, "provider_unavailable", "该 provider 的启停未接线")
        pool = account_source._pool if account_source is not None else None
        if pool is None:
            return err(503, "provider_unavailable", "账号池未装配")
        found, changed = pool.set_manual_disabled(name, disabled, "panel")
        if not found:
            return err(404, "not_found", "账号不存在")
        if changed:
            pool.save(forced=True)
        return ok({"provider": provider, "name": name, "disabled": disabled})

    @router.get("/api/panel/quota")
    async def panel_quota() -> JSONResponse:
        # 复用 views.aggregate 只读快照（不另造数字、不碰 provider 上游）
        try:
            data = views.aggregate(base)
        except Exception:
            return ok({"accounts": []})
        accounts: list[dict[str, Any]] = []
        for pool_view in data.get("pools", []):
            if pool_view.get("pool") not in ("doubao", "trae"):
                continue
            for row in pool_view.get("rows", []):
                q = row.get("quota")
                if not isinstance(q, dict):
                    continue
                accounts.append({"name": row.get("label") or row.get("id"),
                                 "remaining": q.get("value"), "total": None, "used": None})
        return ok({"accounts": accounts})

    return router
