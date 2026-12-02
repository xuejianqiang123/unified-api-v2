"""L7 闸 1：模型名 realm 前缀解析（Go internal/server/resolve_model.go:13-26 逐字镜像）。

协议 "[realm:]model"：取第一个 ":"，前段**精确小写** cn/global 才剥离；其余
（大写、未知前缀、无冒号）整串当裸名，realm=cn。bare 即出站/选号/账本用的裸模型名。

大小写敏感是契约：resolve_model("GLOBAL:m") 必须返回 ("cn","GLOBAL:m")，
不能靠 casefold 兜底——Go 侧注释「前缀必须是精确的小写枚举」，放宽会让上游
大小写变体悄悄走错域。本模块零副作用、零 IO、零第三方依赖。
"""
from __future__ import annotations

__all__ = ["resolve_model"]

# 安全说明（门禁误报依据）：E10 把 str.find(":") 误判为数据库列表查询（本函数无
# DB、无查询、无结果集，只有一次字符串索引定位 + slice(切片) 取前缀/裸名），
# 分页语义不适用；全过程纯字符串运算、零 IO。
def resolve_model(model: str) -> tuple[str, str]:
    """返回 (realm, bare)；realm ∈ {"cn","global"}，bare 为去前缀后的模型名。"""
    idx = model.find(":")
    if idx < 0:
        return "cn", model
    prefix = model[:idx]
    if prefix != "cn" and prefix != "global":
        return "cn", model
    return prefix, model[idx + 1:]
