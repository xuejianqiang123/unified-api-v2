"""GET /api/panel/models（契约 §1.8，v1.5.1 签发；测试台模型下拉别名源）。

只读 config.json aliases（dict：键 = 别名）的六字段视图，零副作用可安全重试：
``{"ok":true,"data":{"aliases":[{alias,providers[],model,context_length,failover,
auto_order}],"total":n}}``。

字段归一（§1.8 行形状，防镀金）：
- providers 恒**数组形**：config 单 provider 归一为一元数组（prod_dispatch.candidates
  同源——去空去重保序，Go panelModels a.Candidates() 口径），读侧不看单数形；
  空候选 → **空数组真值**（G20 兜底移除后不再伪造成 ["workbuddy"]；G28 启动校验
  后此类配置启动即拒，空态只在影子/测试可见）；
- context_length：内部归一 config 无键/非数值 → null（**不猜**）；输出行映射
  null → 0（G22「面板必出 0」，Go ContextLength int 零值面 unified.go:98 +
  panel.go:242 直出）；failover：无键/非 bool → false；
- 行序（G22，Go panelModels autoNames 分组序 panel.go:220-233）：具备自动切换
  （failover 且候选 >1）的别名排前，其余排后；组内按别名**字母序**
  （Go aliasNames = sort.Strings）；auto_order = 排定序 i + 1。
  /v1/models 不受此序影响（自走 models_listing 字母序）；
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
    """config aliases dict → 六字段行列表（G22 分组序，auto_order = 排定序 i + 1）。

    行序（Go panel.go:220-233 autoNames 分组）：failover 且候选 >1 的「自动切换」
    别名排前，其余排后；组内按别名字母序（Go aliasNames = sort.Strings）。
    context_length 内部归一保留 null（无键/非数值不猜，「不得在 alias_rows 内部把
    None 抹成 0」——配置层保留缺省形）；null → 0 的输出行映射在 build_models_router
    发出层做（G22：面板必出 0）。
    """
    if not isinstance(aliases, dict):
        return []
    names = sorted(aliases.keys())  # Go aliasNames() = sort.Strings（UTF-8 字节序同码点序）
    auto: list[Any] = []
    single: list[Any] = []
    for name in names:
        cfg = aliases[name] if isinstance(aliases[name], dict) else {}
        failover = cfg.get("failover")
        fv = failover if isinstance(failover, bool) else False
        if fv and len(prod_dispatch.candidates(cfg)) > 1:
            auto.append(name)
        else:
            single.append(name)
    rows: list[dict[str, Any]] = []
    for i, name in enumerate(auto + single):  # Go ordered := append(autoNames, singleNames...)
        cfg = aliases[name] if isinstance(aliases[name], dict) else {}
        model = cfg.get("model")
        ctx = cfg.get("context_length")
        failover = cfg.get("failover")
        rows.append({
            "alias": str(name),
            "providers": prod_dispatch.candidates(cfg),  # 恒数组形；空候选 = 空数组真值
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
        # G22 输出行映射：context_length null → 0（面板必出 0，Go ContextLength int
        # 零值面）。alias_rows 内部归一保留 null（配置层不抹 0）；/v1/models 因 >0
        # 门槛两键都不出（unified.go:182-185），自走 models_listing 各自的 Go 路径。
        for row in rows:
            if row["context_length"] is None:
                row["context_length"] = 0
        return ok({"aliases": rows, "total": len(rows)})

    return router
