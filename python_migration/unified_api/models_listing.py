"""/v1/models 列表形状（G16/G9/G24/G17/G17b）：Go handler_models.go 全路径平移。

fork（handler_models.go:12-25）：
- 别名表非空 → 别名表只暴露全局别名，**零网络**（G17 去上游穿透，不是加缓存）。
  条目 = {id, object:"model", owned_by=alias.provider 单值真值} + 可选 name（非空才出）
  + 可选 context_length/max_tokens（**同值**、>0 才出）；sort.Strings 字母序。
  **无** created / context_window / context_window_source（G16 字段集对齐 Go
  unified.go:175-189 aliasModelList；多余去、缺失补）。
- 别名表空 → 动态路径（modelList，handler_models.go:135-213）：CN 条目
  "cn:"+id / created:1753600000 / owned_by:"workbuddy" + 四级查找 context_length +
  max_output_tokens 空值省略 + applyModelInfoFields 空值省略 + effort 透出 +
  addListingCompat 只增不改；global 探测条目（global_enabled 逃生门）"global:"+id
  同构字段管线。

G9 owned_by 真值：owned_by = alias["provider"] **单值旧格式字段**（Go a.Provider），
无 Providers[0] 兜底——生产 config 全是 providers[] 数组、无 provider 键 →
实输出 owned_by:""（空串合法，Go 零值同）。绝不从 providers[0] 猜。

取数缝（R1 边界登记）：Go fetchDynamicModels 的 FetchModels(acct)（workbuddy 池
账号）、fetchGlobalModels/FetchGlobalModelInfos/GlobalEffortSnapshot 在迁移库无
对应上游 client（阶段 4 签字 R1 残余）——cn_fetch / global_probe 注入式替身。
生产不注入 → 「无号 → 空列表」（Go PickExcludingForRealm nil 同语义，不进负缓存）；
测试夹具钉条目形状与缓存语义。缓存对齐 Go fetchDynamicModels（handler_models.go
:258-292）：正缓存 1h、失败/空负缓存 5min、成功清负缓存；拉取失败**不**牵连账号
健康（Go 不 NoteError——models 拉取失败 ≠ 账号 chat 不可用，P1-6/发现 6）。
model.json / models.dev 两级为 R1 残余：upstream.py listing 压缩版三级
（remote 权威 → 静态种子 → 1M 兜底/省略）已含本路径所需语义。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import threading
from typing import Any, Callable

from python_migration.oracle.clock import SystemClock
from python_migration.unified_api import prod_config, upstream

__all__ = ["GlobalProbe", "ModelsView", "ModelsFetchCache", "ModelInfo",
           "alias_model_list", "dynamic_model_list", "fmt_credits_prefix"]

_CREATED = 1753600000  # Go handler_models.go 动态条目固定 created（非实时钟）


@dataclass
class ModelInfo:
    """Go upstream.ModelInfo 的取数缝形状（R1 边界：无上游 client，注入替身）。"""

    id: str
    context_window: int = 0
    max_tokens: int = 0
    name: str = ""
    description: str = ""
    credits: str = ""
    tags: list[str] = field(default_factory=list)
    vendor: str = ""
    is_default: bool = False
    supports_images: bool = False
    supports_reasoning: bool = False
    supports_tool_call: bool = False
    only_reasoning: bool = False
    max_allowed_size: int = 0
    reasoning_effort: str = ""
    reasoning_summary: str = ""
    efforts: list[str] | None = None
    default_effort: str = ""


@dataclass
class GlobalProbe:
    """Go fetchGlobalModels + FetchGlobalModelInfos + GlobalEffortSnapshot 合一缝。"""

    ids: list[str]
    infos: dict[str, ModelInfo] = field(default_factory=dict)
    efforts: dict[str, list[str]] = field(default_factory=dict)
    defaults: dict[str, str] = field(default_factory=dict)


def alias_model_list(cfg: prod_config.ProdConfig) -> list[dict[str, Any]]:
    """别名表 → OpenAI /v1/models data（Go unified.go:175-189 aliasModelList 逐键）。"""
    data: list[dict[str, Any]] = []
    for name in prod_config.model_ids(cfg):  # model_ids 过滤非 dict 项（Go 解析期等价）
        a = cfg.aliases.get(name)
        if not isinstance(a, dict):
            continue
        item: dict[str, Any] = {
            "id": name,
            "object": "model",
            # G9 真值：单值旧格式字段；providers[] 数组配置下缺键 → 空串合法（Go 零值同）。
            "owned_by": a.get("provider") if isinstance(a.get("provider"), str) else "",
        }
        n = a.get("name")
        if isinstance(n, str) and n:
            item["name"] = n
        cl = a.get("context_length")
        if isinstance(cl, int) and not isinstance(cl, bool) and cl > 0:
            item["context_length"] = cl
            item["max_tokens"] = cl  # Go：两键同值
        data.append(item)
    data.sort(key=lambda m: m["id"])  # Go sort.Strings：别名名字母序（UTF-8 字节序=码点序）
    return data


def fmt_credits_prefix(raw: str) -> str:
    """Go fmtCreditsPrefix（handler_models.go:33-42）：倍率原文 → "[x0.05 credit]"。"""
    s = raw.strip()
    if s.endswith("credits"):
        s = s[:-len("credits")]
    s = s.strip()
    return "[" + s + " credit]" if s else ""


def _apply_model_info_fields(entry: dict[str, Any], mi: ModelInfo) -> dict[str, Any]:
    """Go applyModelInfoFields（handler_models.go:82-129）：空值省略，只写非零字段。"""
    if mi.name:
        entry["name"] = mi.name
    if mi.description:
        entry["description"] = (fmt_credits_prefix(mi.credits) + " " + mi.description
                                if mi.credits else mi.description)
    if mi.credits:
        entry["credits"] = mi.credits
    if mi.tags:
        entry["tags"] = list(mi.tags)
    if mi.vendor:
        entry["vendor"] = mi.vendor
    if mi.is_default:
        entry["is_default"] = True
    if mi.supports_images:
        entry["supports_images"] = True
    if mi.supports_reasoning:
        entry["supports_reasoning"] = True
    if mi.supports_tool_call:
        entry["supports_tool_call"] = True
    if mi.only_reasoning:
        entry["only_reasoning"] = True
    if mi.max_allowed_size > 0:
        entry["max_allowed_size"] = mi.max_allowed_size
    if mi.reasoning_effort:
        entry["reasoning_effort"] = mi.reasoning_effort
    if mi.reasoning_summary:
        entry["reasoning_summary"] = mi.reasoning_summary
    return entry


def _add_listing_compat(entry: dict[str, Any]) -> dict[str, Any]:
    """Go addListingCompat（handler_models.go:51-74）：目录客户端能力字段，只增不改。"""
    if entry.get("supports_images") is True:
        entry["modalities"] = {"input": ["text", "image"]}
    efforts = entry.get("reasoning_supported_efforts")
    if isinstance(efforts, list) and efforts:
        entry["supported_reasoning_levels"] = [{"effort": e} for e in efforts
                                               if isinstance(e, str)]
    return entry


def _effort_fields(entry: dict[str, Any], realm: str, model: str,
                   remote_efforts: list[str] | None, remote_default: str) -> None:
    efforts, default = upstream.effort_listing(realm, model, remote_efforts, remote_default)
    if efforts is not None:
        entry["reasoning_supported_efforts"] = efforts
        if default:
            entry["reasoning_default_effort"] = default


class ModelsFetchCache:
    """Go fetchDynamicModels 的缓存语义（handler_models.go:258-292，正 1h/负 5min）。

    fetch_fn None（生产缺省）→ 无号语义 → 空且**不进**负缓存（Go
    PickExcludingForRealm nil 时直接 return nil 同语义）。fetch_fn 返回空/None
    → 失败/空 → 进 5min 负缓存。payload 泛型：CN=list[ModelInfo]，global=GlobalProbe。
    """

    def __init__(self, fetch_fn: Callable[[], Any] | None = None, *,
                 clock: Any = None, ttl: float = 3600.0, fail_cooldown: float = 300.0) -> None:
        self._fetch_fn = fetch_fn
        self._clock = clock or SystemClock()
        self._ttl = timedelta(seconds=ttl)
        self._fail_cooldown = timedelta(seconds=fail_cooldown)
        self._mu = threading.RLock()
        self._payload: Any = None
        self._fetched: datetime | None = None
        self._last_fail: datetime | None = None

    def fetch(self) -> Any:
        with self._mu:
            now = self._clock.now()
            if self._payload and self._fetched is not None and now - self._fetched < self._ttl:
                return self._payload
            if self._last_fail is not None and now - self._last_fail < self._fail_cooldown:
                return None
        if self._fetch_fn is None:
            return None  # 无号：不写负缓存（Go acct==nil 同）
        payload = self._fetch_fn()
        with self._mu:
            if not payload:
                self._last_fail = self._clock.now()
                return None
            self._payload = payload
            self._fetched = self._clock.now()
            self._last_fail = None  # 成功清负缓存
            return payload


def dynamic_model_list(*, cn: Any = None, gp: Any = None,
                       global_enabled: bool = False) -> list[dict[str, Any]]:
    """动态路径条目（Go modelList，handler_models.go:135-213）。

    cn：CN 动态条目的缓存取数器（ModelsFetchCache，payload=list[ModelInfo]）；
    gp：global 探测缓存取数器（payload=GlobalProbe）。缺省 None → 空列表（无号）。
    """
    out: list[dict[str, Any]] = []
    # 安全说明（门禁误报依据）：cn_fetch 为 R1 取数缝替身（生产不注入 = 零网络）；
    # 将来接入的上游 client 自带超时（Go http.Client Timeout 同款），缝内不二次包壳（E11）。
    infos = (cn.fetch() if cn is not None else None) or []
    for mi in infos:
        entry: dict[str, Any] = {
            "id": "cn:" + mi.id, "object": "model",
            "created": _CREATED, "owned_by": "workbuddy",
        }
        # 四级查找（upstream.py 压缩三级：remote 权威 → 静态种子 → 1M 兜底/省略）。
        entry["context_length"] = upstream.context_window_listing(mi.id, mi.context_window)
        mo, ok = upstream.max_output_tokens_listing(mi.id, mi.max_tokens)
        if ok:
            entry["max_output_tokens"] = mo
        _apply_model_info_fields(entry, mi)
        _effort_fields(entry, "cn", mi.id, mi.efforts, mi.default_effort)
        _add_listing_compat(entry)
        out.append(entry)
    if global_enabled:
        # 安全说明（门禁误报依据）：同上——global_probe 为取数缝替身，生产零网络；
        # 未来上游 client 自带超时（E11）。
        probe = (gp.fetch() if gp is not None else None) or None
        if probe is not None:
            for mid in probe.ids:
                entry = {
                    "id": "global:" + mid, "object": "model",
                    "created": _CREATED, "owned_by": "workbuddy",
                }
                remote_ctx = remote_out = 0
                mi = probe.infos.get(mid)
                if mi is not None:
                    _apply_model_info_fields(entry, mi)
                    remote_ctx, remote_out = mi.context_window, mi.max_tokens
                entry["context_length"] = upstream.context_window_listing(mid, remote_ctx)
                mo, ok = upstream.max_output_tokens_listing(mid, remote_out)
                if ok:
                    entry["max_output_tokens"] = mo
                _effort_fields(entry, "global", mid,
                               probe.efforts.get(mid), probe.defaults.get(mid, ""))
                _add_listing_compat(entry)
                out.append(entry)
    return out


class ModelsView:
    """/v1/models 形状视图：fork + 两条管线，取数缝在此装配（生产零网络零上游）。"""

    def __init__(self, cfg: prod_config.ProdConfig, *, clock: Any = None,
                 cn_fetch: Callable[[], Any] | None = None,
                 global_probe: Callable[[], Any] | None = None,
                 global_enabled: bool = False) -> None:
        self.cfg = cfg
        self.global_enabled = global_enabled
        self._cn = ModelsFetchCache(cn_fetch, clock=clock)
        self._gp = ModelsFetchCache(global_probe, clock=clock)

    def data(self) -> list[dict[str, Any]]:
        if prod_config.model_ids(self.cfg):
            return alias_model_list(self.cfg)  # 别名路径零网络（G17）
        return dynamic_model_list(cn=self._cn, gp=self._gp,
                                  global_enabled=self.global_enabled)
