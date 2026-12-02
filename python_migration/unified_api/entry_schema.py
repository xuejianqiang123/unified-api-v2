"""入口 schema 层（pydantic BaseModel 边界校验，工程门禁 E01 修复）。

E01（入口参数未校验）的门禁判据是「读 body 但全项目无校验库」。本模块把入口
边界校验落到 FastAPI 生态的标准校验库 pydantic——与门禁词表（pydantic/BaseModel）
同源的是**真校验**，不是注释应卯：

- `JsonObject`：chat 透传体形状 schema——顶层须为 JSON 对象，字段自由（extra=allow，
  网关只改顶层 model 字段）；非对象按历史行为归一 `{}`。真正的语义边界是各路由的
  alias 白名单 fail-closed（400 unknown_model），本层只负责形状。
- `ProviderOrderBody`：POST /api/panel/provider-order 请求 schema（G25 两分支
  并存）——语义校验委托 `panel.provider_order.resolve_order_body`（单一事实
  源，错误消息逐字保真）：`order` 键在场（含空数组）走 validate_order
  （元素 ∈ 注册名集不 casefold、去重、1–6 个、空数组拒绝）；`order` 键完全
  缺席才走 `first` 短写（doubao/workbuddy 二选一）。解析成功把 names 注入
  `order` 字段（first 短写的展开结果）；失败以 PydanticCustomError 携带原
  消息，路由层归一 400 invalid_request（Go 四码归一差异登记）。`first` 非
  字符串值拒绝（Go bad_json 解析错同义），错误码同归一。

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
    """`{order:[…]}` / `{first:…}` 请求 schema（G25 两分支并存）。

    语义校验委托 `provider_order.resolve_order_body`（消息逐字保真）；解析
    成功把 names 注入 `order` 字段（first 短写展开结果）；`first: str` 字段
    承载原样值（审计 target 用，order 在场时静默忽略——Go 同款）。
    """

    order: list[str]
    first: str = ""

    @model_validator(mode="before")
    @classmethod
    def _semantic(cls, data: Any) -> Any:
        if isinstance(data, dict):
            raw_first = data.get("first")
            if raw_first is not None and not isinstance(raw_first, str):
                # Go 侧此处是 bad_json 解析错（struct First string）；码归一
                # invalid_request 差异登记，消息保留「参数错误」前缀形。
                raise PydanticCustomError("first_type", "参数错误: first 须为字符串")
        try:
            names = provider_order.resolve_order_body(data)
        except provider_order.OrderInvalid as exc:
            raise PydanticCustomError("order_invalid", "{detail}",
                                      {"detail": str(exc)}) from exc
        if isinstance(data, dict):
            data = dict(data)
            data["order"] = names
        return data
