"""provider 优先序：校验 / 缺省序 / 补齐 / 持久化（契约 §1.9，v1.6 保版）。

`data/provider_order.json`（override，持久）+ 缺省回退「别名骨干序 + 补齐」。
本模块纯逻辑无 HTTP 面（路由层在 runtime_api.py）：

- `validate_order`：POST body 校验（§1.9 钉死）——元素 ∈ §4.1 枚举、无重复、
  1–6 个；**空数组 400**（Go 实坑同款：空数组静默洗平拖拽结果）；失败信息指名字段。
- `fill_order`：fillProviders 语义——已排相对序不丢，缺失 provider 按 §4.1
  枚举序补尾；全量覆盖的「全量」不指必须全枚举（子集合法，服务端补齐）。
- `default_order`：缺省序 = config aliases 各条 providers 拼接去重首现序为骨干，
  §4.1 枚举序补尾。**判读登记（报架构师待裁）**：契约「再按已接线过滤」取
  「过滤到 §4.1 已知名」口径（防别名链拼写垃圾进序），不按「有无 client」过滤——
  后者会把「Go configProviderOrder 别名配置原序」骨干语义作废（未接线家全沉尾、
  缺省序恒等于枚举序），架构师直发件亦只写「别名骨干序 + fillProviders 补齐」。
- `save_override`：tmp + rename 原子写 + 进程内锁，0600（relay `_save_locked`
  同款落盘纪律）；不动 config.json（不重排用户手写主配置）。写失败向上抛，
  路由层归一 500 大声报错，不静默。
- `load_override`：读侧容忍——缺失/坏行/脏名降级（坏档 WARN + 回缺省序），
  现存 Go 时代档 `{"order":[…]}` 形状直接兼容；顺序补齐无重复（全枚举）。

安全说明（门禁误报依据）：本模块无 HTTP 端点、无登录/短信/支付类敏感面
（rate_limit 不适用）；持久化内容只有 provider 名（§4.1 枚举），无凭据面。
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any

from python_migration.unified_api import gojson, prod_dispatch

__all__ = [
    "PROVIDERS",
    "OrderInvalid",
    "ProviderOrderView",
    "validate_order",
    "fill_order",
    "default_order",
    "load_override",
    "save_override",
    "effective_order",
]

_log = logging.getLogger(__name__)

# §4.1 provider 枚举序（补尾顺序 = 本序）。
PROVIDERS = ("trae", "relay", "doubao", "loomy", "codearts", "workbuddy")
_PROVIDER_SET = frozenset(PROVIDERS)

_LOCK = threading.Lock()  # 进程内写锁：tmp+rename 全程串行化


class OrderInvalid(ValueError):
    """POST body 校验失败（路由层归一 400 invalid_request + 指名字段）。"""


def validate_order(body: Any) -> list[str]:
    """校验 `{order:[…]}`，返回提交序（原样保序）。失败抛 OrderInvalid（指名字段）。"""
    if not isinstance(body, dict):
        raise OrderInvalid("请求体须为 JSON 对象")
    if "order" not in body:
        raise OrderInvalid("order 字段缺失")
    names = body.get("order")
    if not isinstance(names, list):
        raise OrderInvalid("order 须为数组")
    if not names:
        raise OrderInvalid("order 不能为空数组（空数组会静默洗平拖拽结果）")
    if len(names) > len(PROVIDERS):
        raise OrderInvalid(f"order 最多 {len(PROVIDERS)} 个 provider，收到 {len(names)} 个")
    out: list[str] = []
    seen: set[str] = set()
    for x in names:
        if not isinstance(x, str) or x not in _PROVIDER_SET:
            raise OrderInvalid(
                f"order 元素 {x!r} 不是已注册的 provider 名"
                f"（可选：{'/'.join(PROVIDERS)}）")
        if x in seen:
            raise OrderInvalid(f"order 存在重复元素：{x!r}")
        seen.add(x)
        out.append(x)
    return out


def fill_order(names: list[str]) -> list[str]:
    """fillProviders 语义：保相对序去重 + 缺失 provider 按 §4.1 枚举序补尾。"""
    out = list(dict.fromkeys(names))
    seen = set(out)
    for p in PROVIDERS:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def default_order(aliases: Any) -> list[str]:
    """缺省序（source:"config"）：别名 providers 首现序骨干 + 枚举序补尾。

    骨干 = config aliases 各条 providers（prod_dispatch.candidates 归一数组形，
    单 provider / 空回落同源）拼接去重首现序，过滤到 §4.1 已知名；
    枚举序补尾 = fillProviders。
    """
    out: list[str] = []
    seen: set[str] = set()
    if isinstance(aliases, dict):
        for cfg in aliases.values():
            for p in prod_dispatch.candidates(cfg if isinstance(cfg, dict) else {}):
                if p in _PROVIDER_SET and p not in seen:
                    seen.add(p)
                    out.append(p)
    for p in PROVIDERS:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def load_override(path: Path) -> list[str] | None:
    """读 override 序（容忍脏档）；缺失/坏档/空序 → None（调用方回缺省序 + WARN）。"""
    try:
        raw = path.read_bytes()
    except OSError:
        return None  # 缺失/不可读 → 无 override（契约降级句）
    try:
        obj = gojson.loads(raw)
    except ValueError:
        _log.warning("provider_order.json 坏档（JSON 解析失败），回退缺省序：%s", path)
        return None
    if isinstance(obj, dict):
        obj = obj.get("order")
    if not isinstance(obj, list):
        _log.warning("provider_order.json 坏档（order 非数组），回退缺省序：%s", path)
        return None
    names = [x for x in obj if isinstance(x, str) and x in _PROVIDER_SET]
    deduped = list(dict.fromkeys(names))
    if not deduped:
        _log.warning("provider_order.json 无有效 provider 名，回退缺省序：%s", path)
        return None
    return deduped


def save_override(path: Path, order: list[str]) -> None:
    """tmp + rename 原子写（0600，relay `_save_locked` 同款纪律）。失败向上抛。"""
    raw = gojson.dumps({"order": list(order)}, indent="  ") + b"\n"
    tmp = str(path) + ".tmp"
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "wb") as f:
            f.write(raw)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)


def effective_order(aliases: Any, path: Path) -> tuple[list[str], str]:
    """生效序（全 provider 补齐无重复）+ 来源："override" | "config"。"""
    override = load_override(path)
    if override is not None:
        return fill_order(override), "override"
    return default_order(aliases), "config"


class ProviderOrderView:
    """override 序的进程内内存视图（契约 §1.9 v1.7 dispatch 消费面）。

    - 初值 = load_override(path)（重启自文件恢复；缺失/坏档 → None，静默
      回落「无 override」态——Go loadProviderOrder 同款）；
    - `set` = POST 成功后的内存视图切换（数据面对后续请求即时生效；调用方
      保证 save_override 已落盘成功才 set——写失败不静默洗内存态）；
    - `get` = RLock 读一次返回副本（dispatch 每请求只读一次）；
    - **只放 override**，绝不放缺省序（config 缺省序只展示，不进路由）。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._pref: list[str] | None = load_override(path)

    def get(self) -> list[str] | None:
        with self._lock:
            return list(self._pref) if self._pref is not None else None

    def set(self, order: list[str]) -> None:
        with self._lock:
            self._pref = list(order)
