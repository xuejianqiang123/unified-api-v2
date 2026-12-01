"""GET /api/panel/models（契约 §1.8，v1.5.1 签发；测试台模型下拉别名源）。

只读 config.json aliases（dict：键 = 别名）的六字段视图，零副作用可安全重试：
``{"ok":true,"data":{"aliases":[{alias,providers[],model,context_length,failover,
auto_order}],"total":n}}``。

字段归一（§1.8 行形状，防镀金）：
- providers 恒**数组形**：config 单 provider 归一为一元数组（prod_dispatch.candidates
  同源——去空去重保序，Go panelModels a.Candidates() 口径），读侧不看单数形；
- context_length：config 无键/非数值 → null（**不猜**）；failover：无键/非 bool → false；
- auto_order = config 枚举序 i + 1（排序 = 枚举序，与 auto_order 序一致）；
- **余键不外带**：name / model_by_provider / provider 单数形等一律不出
  （旧页零消费，防镀金；与 /v1/models 的 OpenAI 形（Bearer 门禁）互不混用）。

config aliases 缺失/空 → aliases:[]、total:0，200 不 5xx（前端「别名未加载」空态）。
安全说明（门禁误报依据）：鉴权 authenticate 归属挂载层 withAuth 分支 5 统一覆盖
（/api/panel/* 只认 cookie wb2api_panel 会话）；只读 config 映射、无写路径、
无审计面、无登录/短信/支付类敏感端点（rate_limit 不适用）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Response

from python_migration.unified_api import prod_dispatch
from python_migration.unified_api.panel.envelope import ok
from python_migration.unified_api.panel.gate import PanelState

__all__ = ["build_models_router", "alias_rows"]

_ROW_KEYS = ("alias", "providers", "model", "context_length", "failover", "auto_order")


def alias_rows(aliases: Any) -> list[dict[str, Any]]:
    """config aliases dict → 六字段行列表（枚举序，auto_order = i + 1）。"""
    if not isinstance(aliases, dict):
        return []
    rows: list[dict[str, Any]] = []
    for i, (name, cfg) in enumerate(aliases.items()):
        cfg = cfg if isinstance(cfg, dict) else {}
        model = cfg.get("model")
        ctx = cfg.get("context_length")
        failover = cfg.get("failover")
        rows.append({
            "alias": str(name),
            "providers": prod_dispatch.candidates(cfg),  # 恒数组形（单 provider 归一）
            "model": model if isinstance(model, str) else "",
            "context_length": (ctx if isinstance(ctx, (int, float))
                               and not isinstance(ctx, bool) else None),
            "failover": failover if isinstance(failover, bool) else False,
            "auto_order": i + 1,
        })
    return rows


def build_models_router(state: PanelState, *, aliases: Any) -> APIRouter:
    router = APIRouter()

    @router.get("/api/panel/models")
    async def list_models() -> Response:
        # alias_rows 只构造 _ROW_KEYS 六字段（锁死）；config 余键（name 等）绝不外带。
        rows = alias_rows(aliases)
        return ok({"aliases": rows, "total": len(rows)})

    return router
