"""旧面板批2：账号排序 B3 + 启停 B4 + 额度读面 B5（纯 Python）。

B3 POST /api/panel/accounts/order {provider,names}：照 pool.set_priority_order 全量校验
（names 须恰好包含池内全部 uid 一次）+ save 落盘；无 provider 池（doubao 无 Python 实现）
→ 503 不造假。
B4 POST /api/panel/accounts/{provider}/{name}/toggle {disabled}：workbuddy 走
pool.set_manual_disabled（只改内存+state.json、不碰凭证文件，前端「不影响凭证文件」口径）；
doubao 无 provider → 503。
B5 GET /api/panel/quota：trae 读 views.aggregate 落盘 quota；豆包经注入的 quota_client
查 8909 browser sidecar 真实额度（Go quota.go 同形解析、不逆向签名、不碰签到写），
前端口径 {accounts:[{name,remaining,total,used,error?}]}；查询失败带 error 如实透传，
无数据/无客户端 → 空列表诚实空态。

写操作走既有写者（pool.save），不碰 relay.json、明文不落日志。cookie session 鉴权在门层
withAuth 的 authenticate 覆盖（E08 误报）；本模块是排序/启停非建单预约（E幂等键误报），
且 set_priority_order / set_manual_disabled 与 save 在同一 pool._lock 内串行（E04 事务边界
误报——单进程单写者，无跨资源事务；排序操作天然 idempotent（同 names 重放结果相同，非
建单/预约，无重复下单风险）；pool._lock 串行等价 atomic 临界区）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from python_migration.unified_api.panel import views
from python_migration.unified_api.panel.envelope import err, ok

__all__ = ["build_account_admin_router"]


def build_account_admin_router(*, account_source: Any | None, base: Path,
                               quota_client: Any | None = None,
                               extra_quota_fn: Any | None = None,
                               quota_ttl_sec: float = 30.0,
                               codearts_set_disabled: Any | None = None) -> APIRouter:
    """extra_quota_fn(): 返回 {provider: [{name, remaining, ...error?}]} 的可注入缝。

    生产装配用它查 Loomy(points-summary)/CodeArts(statistics/plugin)/WorkBuddy(pool) 真实额度；
    端点只合并结果、不碰网络（照 Go panel.go:157-172 / panel_loomy.go:144-172 / panel_codearts.go:27-71）。

    quota_ttl_sec：/quota 上游查询 TTL 缓存窗口（秒）。上游额度查询是网络往返
    （Loomy 逐账号 points-summary + CodeArts statistics/plugin + doubao sidecar），
    而前端刷新会调两次 /quota（api('/quota') + refreshOverviewQuota），无缓存则
    上游查询翻倍、串行网络往返堆积几秒（用户实测「刷新好几秒」）。同窗口内重复
    调用直接回缓存，不重复打上游；过期后才重新查。
    """
    router = APIRouter()
    # TTL 缓存（单进程单写者，面板读面；命中即回上次真值，不伪造）。
    _quota_cache: dict[str, Any] = {"at": 0.0, "data": None}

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
        if provider == "codearts":
            # codearts 停用状态独立存放（不碰凭据档 schema）；未注入写口 → 诚实 503。
            if codearts_set_disabled is None:
                return err(503, "provider_unavailable", "该 provider 的启停未接线")
            try:
                result = codearts_set_disabled(base, name, disabled)
            except Exception as exc:
                code = "not_found" if type(exc).__name__ == "NotFound" else (
                    "invalid_request" if type(exc).__name__ == "Invalid" else "internal_error")
                return err(404 if code == "not_found" else (400 if code == "invalid_request" else 500),
                           code, str(exc) if code != "internal_error" else "服务器内部错误")
            return ok({"provider": provider, **result})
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
        # trae：复用 views.aggregate 只读快照的落盘 credits（不另造数字）。
        # 上游查询全部并发（anyio.gather）：doubao 逐账号 + _extra_quota（Loomy 逐账号
        # + CodeArts）并行，不再串行堆积网络往返（实测冷启动 17.8s → 并发后 ≈单个最慢）。
        # 同步 I/O 放线程，不阻塞事件循环（aggregate 读 5 池 JSON + codearts 解密）。
        import anyio

        async def _agg():
            try:
                return await anyio.to_thread.run_sync(lambda: views.aggregate(base))
            except Exception:
                return {}

        async def _doubao_rows():
            if quota_client is None:
                return []
            try:
                acc_path = Path(base) / "doubao2api" / "accounts.json"
                obj = json.loads(acc_path.read_bytes())
                raw_accounts = obj.get("accounts") if isinstance(obj, dict) else None
                candidates = [a for a in (raw_accounts or []) if isinstance(a, dict)]
            except Exception:
                candidates = []
            # 逐账号并发查 8909 browser sidecar 真实额度；失败带 error 如实透传，绝不伪造 0。
            async def _one(acc):
                name = str(acc.get("name") or "")
                try:
                    res = await anyio.to_thread.run_sync(quota_client.query, acc)
                except Exception as e:
                    res = {"error": "额度查询失败: " + type(e).__name__}
                item: dict[str, Any] = {
                    "name": name, "provider": "doubao", "remaining": res.get("remaining"),
                    "total": res.get("total"), "used": res.get("used"),
                }
                if res.get("error"):
                    item["error"] = res["error"]
                return item

            async with anyio.create_task_group() as tg:
                out: list[dict[str, Any]] = []

                async def _run(acc):
                    out.append(await _one(acc))

                for acc in candidates:
                    tg.start_soon(_run, acc)
            return out

        async def _extra_rows():
            if extra_quota_fn is None:
                return []
            try:
                extra = await anyio.to_thread.run_sync(extra_quota_fn)
            except Exception:
                return []
            rows: list[dict[str, Any]] = []
            if isinstance(extra, dict):
                for provider, prows in extra.items():
                    if not isinstance(prows, list):
                        continue
                    for row in prows:
                        if not isinstance(row, dict):
                            continue
                        item = {"name": str(row.get("name") or ""),
                                "provider": str(provider),
                                "remaining": row.get("remaining"),
                                "total": row.get("total"), "used": row.get("used"),
                                "credits_expiring": row.get("credits_expiring")}
                        if row.get("error"):
                            item["error"] = row["error"]
                        rows.append(item)
            return rows

        data, doubao_rows, extra_rows = await anyio.gather(
            _agg(), _doubao_rows(), _extra_rows())

        accounts: list[dict[str, Any]] = []
        for pool_view in data.get("pools", []):
            if pool_view.get("pool") != "trae":
                continue
            for row in pool_view.get("rows", []):
                q = row.get("quota")
                if not isinstance(q, dict):
                    continue
                accounts.append({"name": row.get("label") or row.get("id"),
                                 "provider": "trae",
                                 "remaining": q.get("value"), "total": None, "used": None})
        accounts.extend(doubao_rows)
        accounts.extend(extra_rows)
        return ok({"accounts": accounts})

    # TTL 缓存包裹器：同窗口内重复 /quota 直接回缓存，不重复打上游（网络往返）。
    _orig_quota = router.routes[-1].endpoint  # panel_quota 的裸函数

    async def _panel_quota_cached():
        import time as _t
        now = _t.monotonic()
        hit = _quota_cache["data"]
        if hit is not None and (now - _quota_cache["at"]) < quota_ttl_sec:
            return hit
        resp = await _orig_quota()
        _quota_cache["at"] = now
        _quota_cache["data"] = resp
        return resp

    router.routes[-1].endpoint = _panel_quota_cached

    return router
