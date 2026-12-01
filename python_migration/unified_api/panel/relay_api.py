"""relay 管理端点组 P1 核心（契约 §1.4 / §3.2 / §3.6）：状态 + 站点/key 增删改。

挂载（prod_gateway.build_prod_app 末尾，契约 §1.5）：
``app.include_router(build_relay_router(panel, pool=pool, client=client,
writer_ok=...))``。鉴权在 withAuth 分支 5（只认 cookie wb2api_panel），本层
不再重复校验；写端点经 ``relay_ctx.audited_write`` 做单写者自检 + 审计落行。

响应形状按 §3.6 + 三处裁定（v1.3 落盘）+ v1.3.1：
- endpoint/add    → ``{name, key_count: 0}``（建好是空的、接着加 key）；
- endpoint/remove → ``{name, removed_keys: n}``（级联删除代价直接体现）；
- key/add         → ``{fingerprint, label}``（新建）/ ``{fingerprint, label,
  replaces}``（带 replaces_fingerprint 的原子重建，replaces=旧指纹恒给）；
  label=maskKey 派生，明文 key 不回显（铁律 5）。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request, Response

from python_migration.unified_api import relay
from python_migration.unified_api.panel.envelope import err, ok
from python_migration.unified_api.panel.gate import PanelState
from python_migration.unified_api.panel.relay_ctx import RelayCtx, audited_write
from python_migration.unified_api.panel.relay_ext import register_relay_ext
from python_migration.unified_api.panel.relay_valid import (
    Invalid, v_base_url, v_disabled, v_fp, v_key, v_key_opt, v_model_map, v_name,
    v_name_opt, v_priority, v_priority_opt, v_replaces, v_text,
)
from python_migration.unified_api.panel.relay_views import status_payload

__all__ = ["build_relay_router"]

_log = logging.getLogger(__name__)


def _t_name(body: dict) -> str:
    return str(body.get("name", ""))


def _t_fp(body: dict) -> str:
    return str(body.get("fingerprint", ""))


def _t_update(body: dict) -> str:
    """endpoint/update 审计 target 沿用 Go 时代口径：旧名->新名（admin_audit.log 实证）。"""
    old = body.get("name", "")
    new = body.get("new_name")
    new = new.strip() if isinstance(new, str) else ""
    return f"{old}->{new or old}"


def _t_key_add(body: dict) -> str:
    k = body.get("key")
    return relay.fingerprint(k.strip()) if isinstance(k, str) and k.strip() else ""


def _t_replaces(body: dict) -> str:
    v = body.get("replaces_fingerprint")
    return v if isinstance(v, str) else ""


def _key_add_rows(body: dict | None):
    """key/add 审计行展开：原子重建一次调用 = 删+增 2 个写事件 2 行（:213/TC-R-5，
    失败也落行、行状态=调用状态）；新建/非 dict = 单行（回退 default）。"""
    if not isinstance(body, dict):
        return None
    rep = _t_replaces(body)
    if not rep:
        return None
    new_fp = _t_key_add(body) or rep  # 纯重建指纹不变（sha256(key) 不变式）
    return [("relay.key.remove", rep), ("relay.key.add", new_fp)]


# 安全说明（门禁误报依据）：本路由组全部端点鉴权 authenticate 由挂载层 withAuth 分支 5
# 统一覆盖（/api/panel/* 只认 cookie wb2api_panel 会话、Bearer 不串，
# prod_gateway.py withAuth）；路由层不重复校验（同 /v1/* 口径）。
# 写端点另有 audited_write 单写者自检 + 审计落行兜底。
# E29 命中是 register_relay_ext 函数名的 "register" 子串误触（rate_limit 不适用）。
def build_relay_router(state: PanelState, *, pool: relay.Pool, client,
                       writer_ok) -> APIRouter:
    router = APIRouter()
    ctx = RelayCtx(state=state, pool=pool, client=client, writer_ok=writer_ok)

    @router.get("/api/panel/relay/status")
    async def relay_status() -> Response:
        try:
            return ok(status_payload(pool))
        except Exception:
            _log.exception("relay status failed")
            return err(500, "internal_error", "服务器内部错误")

    @router.post("/api/panel/relay/endpoint/add")
    @audited_write(ctx, "relay.endpoint.add", _t_name, "endpoint")
    async def endpoint_add(req: Request, body: dict) -> Response:
        name = v_name(body)
        base_url = v_base_url(body, name)
        mm = v_model_map(body)
        pool.add_endpoint(name, base_url, mm)
        return ok({"name": name, "key_count": 0})

    @router.post("/api/panel/relay/endpoint/update")
    @audited_write(ctx, "relay.endpoint.update", _t_update, "endpoint")
    async def endpoint_update(req: Request, body: dict) -> Response:
        name = v_name(body)
        raw_new = body.get("new_name")
        if raw_new is not None and not isinstance(raw_new, str):
            raise Invalid("new_name 须为字符串")
        new_name = (raw_new or "").strip()
        if new_name:
            v_name({"name": new_name})
        eff = new_name or name
        base_url = v_base_url(body, eff)
        mm = v_model_map(body)
        pool.update_endpoint(name, new_name, base_url, mm)
        return ok({"name": eff})  # 改名保留全部 key 与运行态（§3.2）

    @router.post("/api/panel/relay/endpoint/remove")
    @audited_write(ctx, "relay.endpoint.remove", _t_name, "endpoint")
    async def endpoint_remove(req: Request, body: dict) -> Response:
        name = v_name(body)
        # removed_keys 必须精确：计数与删除同锁（RLock 重入），并发 add 不漏计。
        with pool._lock:
            removed = sum(len(e["keys"]) for e in pool.status() if e["name"] == name)
            pool.remove_endpoint(name)
        return ok({"name": name, "removed_keys": removed})

    @router.post("/api/panel/relay/key/add")
    @audited_write(ctx, "relay.key.add", _t_key_add, "key", rows_of=_key_add_rows)
    async def key_add(req: Request, body: dict) -> Response:
        endpoint = v_name(body, "endpoint")
        if "replaces_fingerprint" in body:
            # 修改路径（v1.3.1 原子重建）：单锁内删+增，失败无中间态
            replaces = v_replaces(body)
            key = v_key_opt(body)          # 空 = 沿用旧明文（纯重建，指纹不变）
            kname = v_name_opt(body)       # 缺省 = 沿用旧 name；显式 "" = 清空
            priority = v_priority_opt(body)  # 缺省 = 沿用旧 priority（不重排）
            out = pool.rebuild_key(endpoint, replaces, key, kname, priority)
            return ok({"fingerprint": out["fingerprint"], "label": out["label"],
                       "replaces": out["replaces"]})  # 明文 key 不回显
        key = v_key(body)
        kname = v_text(body, "name", required=False, cap=64)
        priority = v_priority(body)
        fp = pool.add_key(endpoint, key, kname, priority)
        return ok({"fingerprint": fp, "label": relay.maskKey(key)})  # 明文 key 不回显

    @router.post("/api/panel/relay/key/remove")
    @audited_write(ctx, "relay.key.remove", _t_fp, "key")
    async def key_remove(req: Request, body: dict) -> Response:
        fp = v_fp(body)
        pool.remove_key(fp)  # 不可撤销：二次删 404，零自动重试（§3.3）
        return ok({"fingerprint": fp})

    @router.post("/api/panel/relay/key/toggle")
    @audited_write(ctx, "relay.key.toggle", _t_fp, "key")
    async def key_toggle(req: Request, body: dict) -> Response:
        fp = v_fp(body)
        disabled = v_disabled(body)
        pool.toggle_key(fp, disabled)  # 启用即清冷却（Pool 现语义）
        return ok({"fingerprint": fp, "disabled": disabled})

    @router.post("/api/panel/relay/key/priority")
    @audited_write(ctx, "relay.key.priority", _t_fp, "key")
    async def key_priority(req: Request, body: dict) -> Response:
        fp = v_fp(body)
        priority = v_priority(body, required=True)
        pool.set_key_priority(fp, priority)
        return ok({"fingerprint": fp, "priority": priority})

    register_relay_ext(router, ctx)  # P2 扩展组（随页尽力，不卡验收）
    return router
