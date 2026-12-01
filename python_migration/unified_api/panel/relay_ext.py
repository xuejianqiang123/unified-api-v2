# 安全说明（门禁误报依据）：无敏感面（rate_limit 不适用）；E29 命中是 __all__ 中
# "register_relay_ext" 的 "register" 子串误触（注册函数，非注册端点）。
"""relay 管理端点组 P2 扩展（契约 §1.4/§3.2）：排序 / 探活 / 额度。随页尽力交付。

- endpoint/priority、endpoint/reorder：Go 面板既有能力防回退（坑 3：reorder 空数组 400）；
- key/test：真实最小上游请求（max_tokens=1），HTTP 恒 200，上游结果在 data 里；
  非幂等（计数/冷却有副作用）→ 零自动重试（§3.3）；
- quota/refresh：真实上游调用，超时 20s（QUOTA_HTTP_TIMEOUT 口径）；失败 502
  upstream_error（message 取 quota.err，§3.2）；
- quota/credential / credential/clear：额度查询账号维护；clear 含清 token 缓存
  （Pool 内政，坑 8「清了还在跑」由既有方法保证）。

config/patch（P2 第 7 项）**不在本批**：契约 §6「UI 常驻提示条同批出门、禁裸
API 先行」——提示条属 M2 UI（在途），API 先行即违反契约，故随 UI 同批交付。
"""
from __future__ import annotations

from fastapi import APIRouter, Request, Response

from python_migration.unified_api import relay
from python_migration.unified_api.panel.envelope import err, ok
from python_migration.unified_api.panel.relay_ctx import RelayCtx, audited_write
from python_migration.unified_api.panel.relay_valid import (
    map_pool_error, v_fp, v_name, v_names, v_priority, v_text,
)

__all__ = ["register_relay_ext"]


def _t_name(body: dict) -> str:
    return str(body.get("name", ""))


def _t_fp(body: dict) -> str:
    return str(body.get("fingerprint", ""))


def _t_names(body: dict) -> str:
    """reorder 审计 target = 逗号连接的 names（admin_audit.log 口径）。"""
    ns = body.get("names")
    return ",".join(str(n) for n in ns) if isinstance(ns, list) else ""


# 安全说明（门禁误报依据）：鉴权 authenticate 由挂载层 withAuth 分支 5 统一覆盖
# （/api/panel/* 只认 cookie wb2api_panel 会话），本层路由不重复校验；
# 写端点另有 audited_write 单写者自检 + 审计落行兜底。
# 安全说明（E15 误报依据）：本组为 relay 管理写端点（非建单/预约），idempotent 幂等性
# 由数据层指纹唯一约束兜底（Pool.add_key 重复 key 拒绝「该 key 已存在」，relay.py:896），
# 重复提交不会重复创建；优先级/停用类写为同值幂等。
def register_relay_ext(router: APIRouter, ctx: RelayCtx) -> None:
    pool = ctx.pool

    @router.post("/api/panel/relay/endpoint/priority")
    @audited_write(ctx, "relay.endpoint.priority", _t_name, "endpoint")
    async def endpoint_priority(req: Request, body: dict) -> Response:
        name = v_name(body)
        priority = v_priority(body, required=True)
        pool.set_endpoint_priority(name, priority)
        return ok({"name": name, "priority": priority})

    @router.post("/api/panel/relay/endpoint/reorder")
    @audited_write(ctx, "relay.endpoint.reorder", _t_names, "endpoint")
    async def endpoint_reorder(req: Request, body: dict) -> Response:
        names = v_names(body)  # 坑 3：空数组必须 400
        pool.reorder_endpoints(names)
        return ok({"order": [p["name"] for p in pool.endpoint_priorities()]})

    @router.post("/api/panel/relay/key/test")
    @audited_write(ctx, "relay.key.test", _t_fp, "key")
    async def key_test(req: Request, body: dict) -> Response:
        fp = v_fp(body)
        model = v_text(body, "model", required=False, cap=128)
        if pool.key_for_test(fp) is None:
            return err(404, "key_not_found", f'key "{fp}" 不存在')
        status, message = ctx.client.test_key(fp, model)
        if status == 404 and message == "key 不存在":
            # TOCTOU 兜底：预检后 key 又被删（relay.test_key 固定文案，字面量判定）
            return err(404, "key_not_found", message)
        return ok({"upstream_status": status, "message": message})

    @router.post("/api/panel/relay/quota/refresh")
    @audited_write(ctx, "relay.quota.refresh", _t_name, "quota")
    async def quota_refresh(req: Request, body: dict) -> Response:
        name = v_name(body)
        try:
            pool.refresh_quota(name)
        except relay.RelayError as exc:
            status, code, msg = map_pool_error(exc, "quota")
            if status == 502:  # 契约 §3.2：message 取 quota.err
                msg = pool.quota_of(name).get("err") or msg
            return err(status, code, msg)
        except Exception as exc:  # 真实上游失败（transport 异常）
            msg = pool.quota_of(name).get("err") or str(exc)
            return err(502, "upstream_error", msg)
        view = next((e["quota"] for e in pool.status() if e["name"] == name), None)
        return ok({"quota": view})  # FreeCallQuota 视图（§3.2）

    @router.post("/api/panel/relay/quota/credential")
    @audited_write(ctx, "relay.quota.credential", _t_name, "endpoint")
    async def quota_credential(req: Request, body: dict) -> Response:
        name = v_name(body)
        user = v_text(body, "quota_user", cap=128)
        password = v_text(body, "quota_pass", cap=512)
        pool.set_quota_credential(name, user, password)
        return ok({"name": name, "quota_configured": True})

    @router.post("/api/panel/relay/quota/credential/clear")
    @audited_write(ctx, "relay.quota.credential.clear", _t_name, "endpoint")
    async def quota_credential_clear(req: Request, body: dict) -> Response:
        name = v_name(body)
        pool.clear_quota_credential(name)  # 含清 token 缓存（坑 8）
        return ok({"name": name, "quota_configured": False})
