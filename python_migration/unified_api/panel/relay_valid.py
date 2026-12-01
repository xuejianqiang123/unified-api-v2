"""relay 管理端点的入参校验与错误归一（契约 §3.5 校验落点 + §8 内嵌坑）。

校验只放在 HTTP 入口：字段存在性 / 类型 / 长度 / 枚举 / URL 形态（复用
``relay.validate_endpoint``）；失败归一化为 ``invalid_request`` + 指名字段。
Pool 内部不加防御（同进程类型已保证，契约 §3.5）。

内嵌坑落地（契约 §8）：
- 坑 1：``disabled`` 严格 bool（number 1 不是 true，400 拒绝）；
- 坑 3：reorder 空数组必须 400（否则拖拽结果被静默洗平）；
- 坑 4：``priority`` 负数 400，且 bool 不算 int。
"""
from __future__ import annotations

import re
from typing import Any

from python_migration.unified_api import relay

__all__ = ["Invalid", "v_name", "v_name_opt", "v_key", "v_key_opt", "v_fp",
           "v_replaces", "v_priority", "v_priority_opt", "v_disabled",
           "v_base_url", "v_model_map", "v_names", "v_text", "map_pool_error"]

NAME_MAX = 64
KEY_MAX = 512
TEXT_MAX = 512
_FP_RE = re.compile(r"^[0-9a-f]{16}$")


class Invalid(ValueError):
    """入参校验失败；message 已指名字段（契约 §1.2 invalid_request）。"""


def _field(body: dict[str, Any], name: str) -> Any:
    return body.get(name)


def v_name(body: dict[str, Any], field: str = "name") -> str:
    v = _field(body, field)
    if not isinstance(v, str) or not v.strip():
        raise Invalid(f"{field} 不能为空")
    v = v.strip()
    if len(v) > NAME_MAX:
        raise Invalid(f"{field} 超长（最多 {NAME_MAX} 字符）")
    return v


def v_text(body: dict[str, Any], field: str, *, required: bool = True,
           cap: int = TEXT_MAX) -> str:
    v = _field(body, field)
    if v is None or v == "":
        if required:
            raise Invalid(f"{field} 不能为空")
        return ""
    if not isinstance(v, str):
        raise Invalid(f"{field} 须为字符串")
    v = v.strip()
    if required and not v:
        raise Invalid(f"{field} 不能为空")
    if len(v) > cap:
        raise Invalid(f"{field} 超长（最多 {cap} 字符）")
    return v


def v_key(body: dict[str, Any]) -> str:
    v = _field(body, "key")
    if not isinstance(v, str) or not v.strip():
        raise Invalid("key 不能为空")
    v = v.strip()
    if len(v) > KEY_MAX:
        raise Invalid(f"key 超长（最多 {KEY_MAX} 字符）")
    return v


def v_key_opt(body: dict[str, Any]) -> str:
    """修改路径 key（契约 :221）：缺省/空 = 沿用旧明文（纯重建）；给值 = 换值。"""
    v = _field(body, "key")
    if v is None:
        return ""
    if not isinstance(v, str):
        raise Invalid("key 须为字符串")
    v = v.strip()
    if v and len(v) > KEY_MAX:
        raise Invalid(f"key 超长（最多 {KEY_MAX} 字符）")
    return v


def v_name_opt(body: dict[str, Any], field: str = "name") -> str | None:
    """修改路径 name（契约 :222）：缺省 = None（沿用旧值）；显式 "" = 清空。"""
    if field not in body:
        return None
    v = _field(body, field)
    if not isinstance(v, str):
        raise Invalid(f"{field} 须为字符串")
    v = v.strip()
    if len(v) > NAME_MAX:
        raise Invalid(f"{field} 超长（最多 {NAME_MAX} 字符）")
    return v


def v_fp(body: dict[str, Any]) -> str:
    v = _field(body, "fingerprint")
    if not isinstance(v, str) or not _FP_RE.match(v):
        raise Invalid("fingerprint 须为 16 位小写 hex（sha256 前 16 位）")
    return v


def v_replaces(body: dict[str, Any]) -> str:
    v = _field(body, "replaces_fingerprint")
    if not isinstance(v, str) or not _FP_RE.match(v):
        raise Invalid("replaces_fingerprint 须为 16 位小写 hex（sha256 前 16 位）")
    return v


def v_priority(body: dict[str, Any], *, required: bool = False) -> int:
    v = _field(body, "priority")
    if v is None:
        if required:
            raise Invalid("priority 缺失（须为 ≥0 的整数）")
        return 0
    # bool 不算 int（True 是 1 的历史坑同型）；负数 400（坑 4）。
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise Invalid("priority 须为 ≥0 的整数")
    return v


def v_priority_opt(body: dict[str, Any]) -> int | None:
    """修改路径 priority（契约 :223）：缺省 = None（沿用旧值）；显式值 = 覆盖。"""
    if "priority" not in body:
        return None
    return v_priority(body, required=True)


def v_disabled(body: dict[str, Any]) -> bool:
    v = _field(body, "disabled")
    if not isinstance(v, bool):
        raise Invalid("disabled 须为布尔值")  # 坑 1：严格 bool
    return v


def v_base_url(body: dict[str, Any], name: str) -> str:
    v = _field(body, "base_url")
    if not isinstance(v, str) or not v.strip():
        raise Invalid("base_url 不能为空")
    try:  # 契约 §3.5：URL 形态复用 validate_endpoint
        relay.validate_endpoint({"name": name or "-", "base_url": v})
    except relay.RelayError as exc:
        raise Invalid(str(exc)) from exc
    return v.strip()


def v_model_map(body: dict[str, Any]) -> dict[str, str] | None:
    mm = _field(body, "model_map")
    if mm is None:
        return None
    if not isinstance(mm, dict) or len(mm) > 64:
        raise Invalid("model_map 须为键值对象（最多 64 条）")
    out: dict[str, str] = {}
    for k, v in mm.items():
        if not isinstance(k, str) or not isinstance(v, str) or len(k) > 128 or len(v) > 256:
            raise Invalid("model_map 的键值须为字符串（键 ≤128、值 ≤256）")
        if k.strip():
            out[k.strip()] = v.strip()
    return out


def v_names(body: dict[str, Any]) -> list[str]:
    v = _field(body, "names")
    if not isinstance(v, list) or not v:
        raise Invalid("names 不可为空数组")  # 坑 3：空数组必须 400
    if len(v) > 256:
        raise Invalid("names 超长（最多 256 条）")
    out: list[str] = []
    for item in v:
        if not isinstance(item, str) or not item.strip() or len(item.strip()) > NAME_MAX:
            raise Invalid("names 的每一项须为非空字符串（≤64 字符）")
        out.append(item.strip())
    return out


def map_pool_error(exc: Exception, kind: str) -> tuple[int, str, str]:
    """把 Pool 写方法的 RelayError 归一为契约错误码（§1.2 / §3.2 专属错误）。

    kind：key 操作映射 key_exists/key_not_found；endpoint 操作映射
    endpoint_exists/endpoint_not_found；quota 专供 quota/refresh（上游失败 502）。
    relay.py 既有错误消息是固定文案（「不存在」「已存在」两关键词稳定），
    本映射只认这两词 + kind，不整串比对。
    """
    msg = str(exc)
    if "已存在" in msg:
        return (409, "key_exists", msg) if kind == "key" else (409, "endpoint_exists", msg)
    if "不存在" in msg:
        # 站点缺失 → endpoint_not_found（:197 key/add 错误矩阵：404 两码按对象分）
        if "站点" in msg:
            return 404, "endpoint_not_found", msg
        return (404, "key_not_found", msg) if kind == "key" else (404, "endpoint_not_found", msg)
    if kind == "quota":
        if "未配置额度查询账号" in msg:
            return 400, "invalid_request", msg
        return 502, "upstream_error", msg  # 契约 §3.2：message 另取 quota.err
    return 500, "internal_error", "服务器内部错误"
