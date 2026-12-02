"""provider 优先序：校验 / 种子 / 补齐 / 持久化（契约 §1.9；G23/G25/G26 以 Go 为准）。

`data/provider_order.json`（override，持久，**存提交原样**）+ 缺省回退「首候选
频次种子 + 补齐」。本模块纯逻辑无 HTTP 面（路由层在 runtime_api.py）：

- `validate_order`：POST body `order` 字段校验（§1.9 钉死）——元素 ∈ provider
  注册名集、**精确匹配不 casefold**（Go isKnownProvider map 取键同款；与 first
  的 ToLower 刻意不对称——保真项 9）、无重复、1–6 个；**空数组 400**（Go 实坑
  同款：空数组静默洗平拖拽结果）；失败信息指名字段。
- `resolve_order_body`：G25 `first` 短写两分支并存（Go panel.go:433-447 同款
  语义，拍板 Option A）——`order` 键在场（含空数组）一律走 `validate_order`
  （「空数组 400」契约不丢）；**只在 `order` 键完全缺席**时启用 first 短写：
  first 走 ToLower+TrimSpace，`doubao` → `["doubao","workbuddy"]`、
  `workbuddy` → `["workbuddy","doubao"]`、空 → 400「需要 first…」、其他值 →
  400「first 只能是…」；order 非空时 first 静默忽略（Go 同款）。
- `fill_order`：fillProviders 语义——已排相对序不丢，缺失 provider 按 Go 注册
  Order 补尾。**只在展示出口调用**（G26 纪律：一律 raw 进内存与磁盘、补齐只
  发生在展示函数出口——providerorder.go:100-102 禁令同源：路由吃补齐序会覆盖
  别名自身配置顺序）。
- `default_order`：缺省序**种子** = Go configProviderOrder（panel.go:481-499
  同款）——只统计各别名**首候选**频次、只认 doubao/workbuddy 双值白名单固定
  序、频次 >0 才入选、全空回落 `["doubao","workbuddy"]`。返回种子（1–2 个），
  **不补齐**（算法链 = 种子 → 补齐 → 对外，Go providerOrderView 同款）。
  原「别名骨干序（各条 providers 首现序）」判读是事实错误，已废（拍板⑨A）。
- `load_override`：**fail-closed**（Go normalizeProviderOrder/loadProviderOrder
  同款）——严格 `{"order":[…]}` 形；坏 JSON / 形状不符 / 空数组 / 任一未注册名
  / 任一重复 → **整档拒** None + WARN（不部分生效、不静默去重；Go 侧
  loadProviderOrder 零日志，Python 保留 WARN 如实优于 Go）。成功返回**原样**
  列表（Go normalize 只校验不改值）。
- `save_override`：tmp + rename 原子写 + 进程内锁，0600（relay `_save_locked`
  同款落盘纪律）；存**提交原样**（G26：落盘值 = 提交序，子集提交档里就是子集
  名）。不动 config.json（不重排用户手写主配置）。写失败向上抛，路由层归一
  500 大声报错，不静默。
- `view_order`：GET 展示出口（G23⑤ 启动快照）——读内存视图（视图缺席回退
  load_override 现读，直连路由的测试形态）；非空 → `(fill_order(pref),
  "override")`，空 → `(fill_order(default_order(aliases)), "config")`。
  改档必须重启才生效（Go 启动快照同款，消除「活文件」假象）。

安全说明（门禁误报依据）：本模块无 HTTP 端点、无登录/短信/支付类敏感面
（rate_limit 不适用）；持久化内容只有 provider 名（注册表名集），无凭据面。
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any

from python_migration.unified_api import aliasnorm, gojson, prod_dispatch

__all__ = [
    "PROVIDERS",
    "OrderInvalid",
    "ProviderOrderView",
    "validate_order",
    "resolve_order_body",
    "fill_order",
    "default_order",
    "load_override",
    "save_override",
    "view_order",
]

_log = logging.getLogger(__name__)

# Go 注册 Order（provider_table Order 10-60：workbuddy 10 / doubao 20 / trae 30 /
# loomy 40 / codearts 50 / relay 60）——补齐尾序 = 本序（G23②③ 与 Go 同源，
# aliasnorm.PROVIDER_ORDER 单源）。名集合 = provider 注册表六家（§4.1 枚举同集）。
PROVIDERS = aliasnorm.PROVIDER_ORDER
_PROVIDER_SET = frozenset(PROVIDERS)

# configProviderOrder 双值白名单（Go panel.go:490 固定序：doubao 先、workbuddy 后）。
_SEED_WHITELIST = ("doubao", "workbuddy")

_LOCK = threading.Lock()  # 进程内写锁：tmp+rename 全程串行化


class OrderInvalid(ValueError):
    """POST body 校验失败（路由层归一 400 invalid_request + 指名字段）。"""


def validate_order(body: Any) -> list[str]:
    """校验 `{order:[…]}`，返回提交序（原样保序）。失败抛 OrderInvalid（指名字段）。

    元素精确匹配注册名（**不 casefold**，Go isKnownProvider map 取键同款）；
    无重复；1–6 个；空数组 400（契约 §1.9 明文）。
    """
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


def resolve_order_body(body: Any) -> list[str]:
    """G25 请求体语义解析（两分支并存，Go panel.go:433-447 同款；消息逐字保真）。

    `order` 键在场（含空数组）→ `validate_order`（「空数组 400」契约不丢——
    拍板 Option A：Go `len(order)==0` 才读 first 的写法会把空数组挤进 first
    分支，此处刻意不同）；`order` 键**完全缺席**才启用 `first` 短写：值走
    ToLower+TrimSpace，doubao/workbuddy 各把该侧排第一、另一侧排第二；空值
    （缺键/None/空串/纯空白）→「需要 first…」；其他值 →「first 只能是…」。
    order 非空时 first 静默忽略（Go 同款，不做互斥校验）。
    """
    if not isinstance(body, dict):
        raise OrderInvalid("请求体须为 JSON 对象")
    if "order" in body:
        return validate_order(body)
    raw_first = body.get("first")
    if raw_first is None or (isinstance(raw_first, str) and not raw_first.strip()):
        raise OrderInvalid('需要 first（"doubao" 或 "workbuddy"）或 order 数组')
    if isinstance(raw_first, str):
        first = raw_first.strip().lower()
    else:
        # 非字符串 first 走「其他值」分支（Go 侧此处是 bad_json 解析错，
        # 错误码归一 invalid_request 差异登记；消息保四分支文案）。
        first = ""
    if first == "doubao":
        return ["doubao", "workbuddy"]
    if first == "workbuddy":
        return ["workbuddy", "doubao"]
    raise OrderInvalid('first 只能是 "doubao" 或 "workbuddy"')


def fill_order(names: list[str]) -> list[str]:
    """fillProviders 语义：保相对序去重 + 缺失 provider 按 Go 注册 Order 补尾。

    **只在展示出口调用**（G26：raw 进内存与磁盘，补齐只在展示函数出口）。
    """
    out = list(dict.fromkeys(names))
    seen = set(out)
    for p in PROVIDERS:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def default_order(aliases: Any) -> list[str]:
    """缺省序**种子**（source:"config"；Go configProviderOrder panel.go:481-499 同款）。

    只统计各别名**首候选**（prod_dispatch.candidates 首元素，Go a.Candidates()[0]
    同源）频次；只认 doubao/workbuddy 双值白名单固定序、频次 >0 才入选；全空
    回落 `["doubao","workbuddy"]`。返回值是种子（1–2 个），**不补齐**——补齐在
    展示出口 view_order（算法链 = 种子 → 补齐 → 对外）。
    """
    counts: dict[str, int] = {}
    if isinstance(aliases, dict):
        for cfg in aliases.values():
            c = prod_dispatch.candidates(cfg if isinstance(cfg, dict) else {})
            if c:
                counts[c[0]] = counts.get(c[0], 0) + 1
    out = [p for p in _SEED_WHITELIST if counts.get(p, 0) > 0]
    return out or list(_SEED_WHITELIST)


def load_override(path: Path) -> list[str] | None:
    """读 override 序（G23④ fail-closed，Go loadProviderOrder/normalizeProviderOrder
    同款）：严格 `{"order":[…]}` 形；坏 JSON / 形状不符 / 空数组 / 任一未注册名 /
    任一重复 → **整档拒** None + WARN（不部分生效、不静默去重）。成功返回
    **原样**列表（normalize 只校验不改值，不补齐不去重）。"""
    try:
        raw = path.read_bytes()
    except OSError:
        return None  # 缺失/不可读 → 无 override（契约降级句）
    try:
        obj = gojson.loads(raw)
    except ValueError:
        _log.warning("provider_order.json 坏档（JSON 解析失败），整档拒回缺省序：%s", path)
        return None
    # 严格 {"order":[…]} 形（Go json.Unmarshal 进 struct 同款：裸数组/非对象/缺键皆拒）。
    if not isinstance(obj, dict) or not isinstance(obj.get("order"), list):
        _log.warning("provider_order.json 坏档（非 {order:[…]} 形），整档拒回缺省序：%s", path)
        return None
    names = obj["order"]
    seen: set[str] = set()
    ok = bool(names)  # 空数组整档拒（Go normalize len==0 → ErrInvalid）
    for x in names:
        if not isinstance(x, str) or x not in _PROVIDER_SET or x in seen:
            ok = False  # 未注册名/非字符串/重复项：整档拒（Go os.ErrInvalid 同款）
            break
        seen.add(x)
    if not ok:
        _log.warning("provider_order.json 含非法项（空序/未注册名/重复），整档拒回缺省序：%s", path)
        return None
    return list(names)


def save_override(path: Path, order: list[str]) -> None:
    """tmp + rename 原子写（0600，relay `_save_locked` 同款纪律）。

    存**提交原样**（G26：Go normalizeProviderOrder 只校验不改值，落盘值 =
    提交序）。失败向上抛。"""
    raw = gojson.dumps({"order": list(order)}, indent="  ") + b"\n"
    tmp = str(path) + ".tmp"
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "wb") as f:
            f.write(raw)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)


def view_order(order_view: Any, aliases: Any, path: Path) -> tuple[list[str], str]:
    """GET 展示出口（G23⑤ 启动快照 + G26 补齐只在出口）：生效序（全 provider
    补齐无重复）+ 来源 `"override"` | `"config"`。

    读**内存视图**（启动快照 + POST 切换；视图缺席回退 load_override 现读，
    仅直连路由的测试形态用）；非空 → `fill_order(pref)` + `"override"`，空 →
    `fill_order(default_order(aliases))` + `"config"`。绕过面板手改档须重启
    才生效（Go 启动快照同款——展示与生效一致，无「活文件」假象）。
    """
    pref = order_view.get() if order_view is not None else load_override(path)
    if pref:
        return fill_order(pref), "override"
    return fill_order(default_order(aliases)), "config"


class ProviderOrderView:
    """override 序的进程内内存视图（契约 §1.9 v1.7 dispatch 消费面）。

    - 初值 = load_override(path)（重启自文件恢复；缺失/坏档/非法项 fail-closed
      → None，静默回落「无 override」态——Go loadProviderOrder 同款）；
    - `set` = POST 成功后的内存视图切换——写入**提交原样** names（G26：raw 进
      内存与磁盘、补齐只在展示出口；调用方保证 save_override 已落盘成功才
      set——写失败不静默洗内存态）；
    - `get` = RLock 读一次返回副本（dispatch 每请求只读一次，吃 raw 不补齐——
      providerorder.go:100-102 禁令：路由吃补齐序会覆盖别名自身配置顺序）；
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
