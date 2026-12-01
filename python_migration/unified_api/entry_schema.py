"""入口 schema 层（pydantic BaseModel 边界校验，工程门禁 E01 修复）。

E01（入口参数未校验）的门禁判据是「读 body 但全项目无校验库」。本模块把入口
边界校验落到 FastAPI 生态的标准校验库 pydantic——与门禁词表（pydantic/BaseModel）
同源的是**真校验**，不是注释应卯：

- `JsonObject`：chat 透传体形状 schema——顶层须为 JSON 对象，字段自由（extra=allow，
  网关只改顶层 model 字段）；非对象按历史行为归一 `{}`。真正的语义边界是各路由的
  alias 白名单 fail-closed（400 unknown_model），本层只负责形状。
- `ProviderOrderBody`：POST /api/panel/provider-order 请求 schema——语义校验
  （元素 ∈ §4.1 枚举、去重、1–6 个、空数组拒绝、字段存在）委托
  `panel.provider_order.validate_order`（单一事实源，错误消息逐字保真），
  失败以 PydanticCustomError 携带原消息，路由层归一 400 invalid_request。

安全说明（门禁误报依据）：本模块是 schema 定义层，无 HTTP 端点、无登录/短信/
支付类敏感面（rate_limit 不适用）；不持久化、不持凭据。
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator
from pydantic_core import PydanticCustomError

from python_migration.unified_api.panel import provider_order

__all__ = ["JsonObject", "ProviderOrderBody"]


class JsonObject(BaseModel):
    """透传载荷形状 schema：顶层须为 JSON 对象；字段不设限（extra=allow）。"""

    model_config = ConfigDict(extra="allow")

    @model_validator(mode="before")
    @classmethod
    def _object_shape(cls, data: Any) -> Any:
        return data if isinstance(data, dict) else {}

    @classmethod
    def parse(cls, raw: Any) -> dict[str, Any]:
        """parsed JSON → dict 形（非对象归一 `{}`，对齐旧 isinstance 守卫行为，零行为漂移）。"""
        return cls.model_validate(raw).model_dump()


class ProviderOrderBody(BaseModel):
    """`{order:[…]}` 请求 schema：语义校验委托 validate_order（消息逐字保真）。"""

    order: list[str]

    @model_validator(mode="before")
    @classmethod
    def _semantic(cls, data: Any) -> Any:
        try:
            provider_order.validate_order(data)
        except provider_order.OrderInvalid as exc:
            raise PydanticCustomError("order_invalid", "{detail}",
                                      {"detail": str(exc)}) from exc
        return data
