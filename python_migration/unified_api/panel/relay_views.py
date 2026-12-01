"""GET /api/panel/relay/status 响应塑形（契约 §3.6，v1.3）。

输入 = ``Pool.status()``（含 ``_view_of`` 逐 key 视图）+ ``Pool.health()``；
输出 = 契约 §3.6 字段面，逐字对齐。

两层词汇防混（v1.3 修正 1）：key 级 ``state`` 三态（disabled / cooling / healthy，
disabled 优先），``health`` 一词仅限 Pool 级（``summary.healthy_keys`` 与
``Pool.health()`` 同源）；key/endpoint 级字段禁止命名 health。
``quota_user`` 不进响应（凭据面脱敏从紧，契约 §3.6）；quota 无配置时 null。
``cool_until``（v1.3.1 :293）：relay.json 原生形态零换算透传（_view_of 同源），
sentinel ``0001-01-01T00:00:00Z`` = 未冷却，UI 钟面以此为取数源。
``cool_kind`` 视图归一：仅冷却期（remaining>0）吐真值，否则吐空串——空串
= 无（:292）；toggle 启用后 cool_until 已清但 raw cool_kind 可能残留旧值，
不归一会把「非冷却」谎报成「某种冷却原因」。
"""
from __future__ import annotations

from typing import Any

__all__ = ["status_payload"]


def _key_view(kv: dict[str, Any]) -> dict[str, Any]:
    """_view_of 视图 → §3.6 key 形状：masked→label，disabled/cooling→state 三态。"""
    if kv["disabled"]:
        state = "disabled"                    # disabled 优先（契约 §3.6 字段口径）
    elif kv["cool_remaining_sec"] > 0:
        state = "cooling"
    else:
        state = "healthy"
    out = {
        "fingerprint": kv["fingerprint"], "label": kv["masked"],
        "name": kv["name"], "priority": kv["priority"],
        "state": state, "enabled": not kv["disabled"],
        "cool_until": kv["cool_until"],   # v1.3.1 原生形态零换算透传（:293）
        "cool_remaining_sec": kv["cool_remaining_sec"],
        # "" = 无（:292）：仅冷却期吐原因，非冷却不吐残留旧值
        "cool_kind": kv["cool_kind"] if kv["cool_remaining_sec"] > 0 else "",
        "consec_fails": kv["consec_fails"],
        "success_count": kv["success_count"], "err_total": kv["err_total"],
        "last_err": kv["last_err"],
        "last_success": kv["last_success"], "last_used": kv["last_used"],
    }
    return out


def status_payload(pool: Any) -> dict[str, Any]:
    """Pool 视图 → §3.6 响应 data。异常上抛由路由层兜 500。"""
    endpoints_out: list[dict[str, Any]] = []
    total_keys = 0
    for e in pool.status():
        keys = [_key_view(kv) for kv in e["keys"]]
        healthy = sum(1 for k in keys if k["state"] == "healthy")
        total_keys += len(keys)
        endpoints_out.append({
            "name": e["name"], "base_url": e["base_url"],
            "model_map": e["model_map"], "priority": e["priority"],
            "key_counts": {"healthy": healthy, "total": len(keys)},
            "quota_configured": e["quota_configured"],
            # 契约 §3.6：quota = FreeCallQuota 视图；无配置时 null（不泄残留视图）。
            "quota": e["quota"] if e["quota_configured"] else None,
            "keys": keys,
        })
    healthy_keys, _ = pool.health()      # Pool 级 health（与 GET /status 同源）
    return {
        "endpoints": endpoints_out,
        "summary": {"endpoints": len(endpoints_out), "keys": total_keys,
                    "healthy_keys": healthy_keys},
    }
