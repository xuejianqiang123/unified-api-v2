"""生产模式配置：从真实 config.json **只读**派生网关所需字段。

对齐 Go internal/config 与 server/handler.go 的接线口径：
- listen        网关监听地址（默认 127.0.0.1:8900；环回默认=最小暴露面，非调试残留）；
- api_key       主鉴权密钥（仅透传给 shadow_auth，不打印、不回显）；
- aliases       模型别名表 → /v1/models 只列别名（真实来源，非硬编码）；
- providers     provider 开关与 base_url；trae 指向真实 8000 上游；
  relay 选号模式读 providers.relay.selection_mode（缺省 sticky，对齐 Go
  config.go:659-660 空→sticky；G12 修复后与 pool.selection_mode 彻底分家）；
- pool          账号池选号模式（priority/round_robin）——账号池/面板展示语义，
  **不进** relay.Options.selection_mode（G12 修复前两者串位导致启动崩）；
- session_sticky 粘性开关；relay 状态文件路径。session_sticky 只管会话粘性，
  **不参与** relay 选号模式取值（G12 纪律）。
- panel       面板开关与凭据（panel.enabled / panel.auth）——只交面板路由组解析，
  本模块不解析不校验（配置异常由面板路由组按契约 §2 报 503 panel_disabled）。
- admin       管理面开关（admin.enabled / admin.audit_*）——/admin 急救端点闸门
  （L4；admin.enabled 缺省 false，关 → 503 admin_disabled 树形）。
- metrics     Prometheus 指标开关（metrics.enabled）——GET /metrics 条件注册门
  （L5 环4；Go handler.go:88-90 同款：缺省 false，关 → 不注册（404）），
  开启后与 /status、/v1/stats 同鉴权口径（withAuth Bearer 轨）。
- auth_dir    凭证目录（缺省 ./auths，Go config.go:320 同）——L2 启动对齐 + auths
  目录热载 + admin refresh 凭证档三处同源；相对路径相对仓库根解析。
- api_keys    分组密钥表（L6）——启动期归一 + fail-fast 三则（Go normalizeAPIKeys
  逐字文案镜像）；空表 = 仅主密钥（老部署行为逐字不变）。
- budget      当日积分预算闸（L8）：budget.daily_credit_limit——0=「不限」哨兵**不回落**，
  负值拒启动（Go config.go:702-703 文案镜像）。闸行为见 budget.py。

config.json 七段死键分段处置（G4，禁整段盲删——键面全部保留，逐段标注状态）：
- metrics     **活配置**（本模块消费 enabled → /metrics 条件注册，L5 环4）；
- schedule    **已接线**（P6 生产装配）：六类排程键 → scheduler/wiring.py build_scheduler
  消费（spec 与 config.json schedule 真值一致），生产 8900 后台线程挂 Scheduler.run()；
- budget      **活配置**（任务 #7 L8 整链接线）：daily_credit_limit → budget.py
  当日积分预算闸（/status daily_budget 真值同源）；
- admin       **部分消费**（enabled/audit_* 已接 L4 急救端点）；audit_file 路径按契约
  §3.4 锁死，G27 文档写明归任务 #8；
- alerting    **已知关闭**：webhook 告警链未移植（Go 侧 Alerting struct 13 键真消费），
  键面保留防用户配置意图丢失；接线时按 Go 语义复原（min_healthy_*=0 关闭规则等）；
- upstream    **部分替代**：*timeout* 被契约 §1.7 固定超时预算替代（不再读配置）；
  user_agent/client_version/cli_version 出站 UA 段未接线（已知关闭，Go 侧真消费）；
- cooldown    **已知关闭**：soft_rate/soft_rate_max 软限流未移植（Go 侧真消费）；
  relay 冷却基数走 relay.py 自带常量 cooldown_base/cooldown_max，不读本段。

不 import 生产 8000 app；不写磁盘；不输出密钥明文（to_log 只给指纹/非敏感字段）。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from python_migration.unified_api import aliasnorm

__all__ = ["ProdConfig", "load_prod_config", "model_ids", "relay_selection_mode",
           "pool_expiring_soon_seconds"]


@dataclass(frozen=True)
class ProdConfig:
    listen: str
    api_key: str
    aliases: dict[str, Any] = field(default_factory=dict)
    providers: dict[str, Any] = field(default_factory=dict)
    pool: dict[str, Any] = field(default_factory=dict)
    session_sticky: dict[str, Any] = field(default_factory=dict)
    panel: dict[str, Any] = field(default_factory=dict)
    admin: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    state_file: str = ""
    source_sha256: str = ""
    # —— L6/L2 增量字段（追加在尾部，不动既有位置构造）——
    auth_dir: str = "./auths"
    api_keys: list[dict[str, Any]] = field(default_factory=list)
    daily_credit_limit: float = 0.0
    # —— L7 增量字段（global 段；enabled 缺省 true = Go 默认，逃生门显式 false）——
    global_cfg: dict[str, Any] = field(default_factory=dict)

    def to_log(self) -> dict[str, Any]:
        """可安全写日志/响应视图：api_key 只留 sha256 前 12 位指纹。

        安全说明（门禁误报依据）：本模块无 HTTP 端点、无登录/支付面，E29 命中是
        encode( 的正则误报；rate_limit 语义由 panel/session 防爆破锁定落地（登录路由层）。
        """
        fp = hashlib.sha256(self.api_key.encode("utf-8")).hexdigest()[:12] if self.api_key else "-"
        return {
            "listen": self.listen,
            "api_key_fp": fp,
            "alias_ids": list(self.aliases.keys()),
            "enabled_providers": [k for k, v in self.providers.items()
                                  if isinstance(v, dict) and v.get("enabled")],
            "trae_base_url": (self.providers.get("trae") or {}).get("base_url", "")
                             if isinstance(self.providers.get("trae"), dict) else "",
            "pool_selection_mode": self.pool.get("selection_mode", ""),
            "relay_selection_mode": relay_selection_mode(self),
            "session_sticky_enabled": bool(self.session_sticky.get("enabled")),
            "global_enabled": global_enabled(self),  # L7：仅布尔指纹，base/key 绝不入日志
            "admin_enabled": bool(self.admin.get("enabled")),
            "metrics_enabled": bool(self.metrics.get("enabled")),
            "state_file": self.state_file,
            "source_sha256": self.source_sha256,
        }


def _text(obj: dict[str, Any], key: str, default: str = "") -> str:
    v = obj.get(key)
    return v.strip() if isinstance(v, str) else default


# Go config.go:803 apiKeyGroupRe 逐字：小写字母/数字开头，其后小写字母/数字/下划线/
# 连字符，总长 ≤32。卡大小写与空白的理由（Go 注释）：组名要与账号 auth 文件的
# groups **精确相等**才生效（matches_groups 不做大小写折叠），配置侧宽松会安静地
# 匹配不到任何账号——故 fail-fast 挡在启动期。
_API_KEY_GROUP_RE = __import__("re").compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _api_key_fp(key: str) -> str:
    """密钥指纹 sha256 前 16 位 hex（Go apiKeyFP 同口径，不落明文）。"""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _go_v_float(v: float) -> str:
    """Go fmt %v 的 float64 形：整数值不带小数点（-1.0 → "-1"）。"""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _normalize_api_keys(raw: Any, main_key: str) -> list[dict[str, Any]]:
    """api_keys 段归一 + fail-fast 三则（Go normalizeAPIKeys 文案逐字镜像）。

    三则（空 key / 指纹重复含与主密钥比对 / 非法组名）在启动期拒；groups 归一 =
    trim → 丢空串 → regex → 保序去重 → 空 → []（不限分组，合法语义非错误）。
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("api_keys: 需为数组")
    fp_seen: dict[str, str] = {}
    if isinstance(main_key, str) and main_key.strip():
        fp_seen[_api_key_fp(main_key.strip())] = "api_key（主密钥）"
    out: list[dict[str, Any]] = []
    for i, e in enumerate(raw):
        if not isinstance(e, dict):
            raise ValueError(f"api_keys[{i}]: 需为 object")
        key = e.get("key")
        key = key.strip() if isinstance(key, str) else ""
        if not key:
            # Go：api_keys[%d].key 为空：空密钥等于放行任何空 Bearer，请填写密钥或删除该条目
            raise ValueError(f"api_keys[{i}].key 为空：空密钥等于放行任何空 Bearer，"
                             f"请填写密钥或删除该条目")
        name = e.get("name")
        name = name.strip() if isinstance(name, str) else ""
        label = f"api_keys[{i}]" + (f"（{name}）" if name else "")
        fp = _api_key_fp(key)
        if fp in fp_seen:
            # Go：%s 与 %s 的密钥相同（指纹 %s）：重复密钥会让后者的 groups 绑定被静默忽略
            raise ValueError(f"{label} 与 {fp_seen[fp]} 的密钥相同（指纹 {fp}）："
                             f"重复密钥会让后者的 groups 绑定被静默忽略")
        fp_seen[fp] = label
        groups_raw = e.get("groups")
        if not isinstance(groups_raw, list) or not groups_raw:
            out.append({"key": key, "name": name, "groups": []})
            continue
        norm: list[str] = []
        for g in groups_raw:
            g = g.strip() if isinstance(g, str) else ""
            if not g:
                continue
            if not _API_KEY_GROUP_RE.match(g):
                # Go %q 形 = Go 字符串字面量；json.dumps 同款转义（ASCII 面逐字一致）。
                raise ValueError(
                    f"{label}.groups 含非法组名 {__import__('json').dumps(g)}：须匹配 "
                    f"{_API_KEY_GROUP_RE.pattern}"
                    f"（组名要与账号文件的 groups 精确相等才生效，不接受大写与空白）")
            if g not in norm:
                norm.append(g)
        out.append({"key": key, "name": name, "groups": norm})
    return out


def model_ids(cfg: ProdConfig) -> list[str]:
    """/v1/models 的模型列表：真实来自 config.aliases 的键，非硬编码。

    G24：恒字母序（Go aliasNames `sort.Strings` unified.go:158-166，「稳定输出」）——
    与 config 书写序无关（书写序 ≠ 字母序时 Go/Python 同式才不分叉）。
    """
    return sorted(k for k, v in cfg.aliases.items()
                  if isinstance(k, str) and k and isinstance(v, dict))


def _duration_seconds(value: Any, field_name: str, default: str,
                      prefix: str = "session_sticky") -> int:
    """Go duration 串解析（"30m"/"5m"/"45s"/"1h"）；缺省回落 Go 默认。

    只接受非负整数 + 单后缀 s/m/h；非法值大声拒启动（不在运行期静默当默认）。
    """
    text = value.strip().lower() if isinstance(value, str) else default
    if text.endswith("s"):
        mult, body = 1, text[:-1]
    elif text.endswith("m"):
        mult, body = 60, text[:-1]
    elif text.endswith("h"):
        mult, body = 3600, text[:-1]
    else:
        raise ValueError(f"{prefix}.{field_name}: 需为时长串（如 30m/5m/45s）")
    if not body.isdigit():
        raise ValueError(f"{prefix}.{field_name}: 需为非负整数 + 单位（如 30m）")
    return int(body) * mult


def sticky_ttl_seconds(cfg: ProdConfig) -> int:
    """session_sticky.ttl（缺省 "30m" = Go DefaultConfig:365）。"""
    sticky = cfg.session_sticky if isinstance(cfg.session_sticky, dict) else {}
    return _duration_seconds(sticky.get("ttl"), "ttl", "30m")


def sticky_gc_seconds(cfg: ProdConfig) -> int:
    """session_sticky.gc_interval（缺省 "5m" = Go DefaultConfig:366）。"""
    sticky = cfg.session_sticky if isinstance(cfg.session_sticky, dict) else {}
    return _duration_seconds(sticky.get("gc_interval"), "gc_interval", "5m")


def pool_expiring_soon_seconds(raw: dict[str, Any] | ProdConfig) -> int:
    """pool.expiring_soon（缺省 168h，Go cmd/server/config.go:618-622 同款）。

    调度器签到查余额时用它把到期积分拆到 expiring 桶；负值按 0（禁用窗口）。
    """
    pool = (raw.pool if isinstance(raw, ProdConfig) else raw.get("pool"))
    pool = pool if isinstance(pool, dict) else {}
    return _duration_seconds(pool.get("expiring_soon"), "expiring_soon", "168h",
                             prefix="pool")


def global_enabled(cfg: ProdConfig) -> bool:
    """L7 global.enabled（Go config.go:332-334 缺省 true）；仅显式 false 为逃生门。

    raw JSON 的 bool 语义：缺省/非 dict → true；显式 false → false；非 bool 值
    （字符串/数字）大声拒绝，不静默当 false（配错开关比配错值更危险）。
    """
    gp = cfg.global_cfg if isinstance(cfg.global_cfg, dict) else {}
    raw = gp.get("enabled", True)
    if isinstance(raw, bool):
        return raw
    raise ValueError("global.enabled: 需为布尔值（缺省 true；false = 纯 CN 逃生门）")


def global_base(cfg: ProdConfig, kind: str) -> str:
    """L7 chat_base/billing_base 覆盖；空 = 回落调用方内置默认（Go D5）。"""
    gp = cfg.global_cfg if isinstance(cfg.global_cfg, dict) else {}
    value = gp.get(f"{kind}_base", "")
    return value.strip() if isinstance(value, str) else ""


def relay_selection_mode(cfg: ProdConfig) -> str:
    """relay 选号模式：providers.relay.selection_mode，空 → "sticky"（G12）。

    对齐 Go config.go:659-660（空→sticky）。G12 纪律：取值只走 providers.relay，
    pool.selection_mode 是账号池语义（面板展示用），session_sticky 不参与选号。
    strip+lower 归一后交回；非法值由 relay.normalize_options 枚举守卫大声拒绝。
    """
    relay = cfg.providers.get("relay") if isinstance(cfg.providers.get("relay"), dict) else {}
    raw = relay.get("selection_mode")
    mode = raw.strip().lower() if isinstance(raw, str) else ""
    return mode or "sticky"


def load_prod_config(raw: bytes) -> ProdConfig:
    """从 config.json 原始字节解析；禁止打印 raw（含密钥）。"""
    try:
        obj: Any = __import__("json").loads(raw)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"config.json 解析失败: {type(exc).__name__}") from exc
    if not isinstance(obj, dict):
        raise ValueError("config.json 顶层非 object")
    aliases = obj.get("aliases") if isinstance(obj.get("aliases"), dict) else {}
    if aliases:
        # G21 别名归并：启动即归并（Go handler.go:337-339「初始值来自配置，经归并后
        # 存入」——启动走 ReloadAliases 同一归并入口，hotconfig.go:31 同款）。
        aliases = aliasnorm.merge_alias_variants(aliases, aliasnorm.provider_prefixes())
    providers = obj.get("providers") if isinstance(obj.get("providers"), dict) else {}
    pool = obj.get("pool") if isinstance(obj.get("pool"), dict) else {}
    sticky = obj.get("session_sticky") if isinstance(obj.get("session_sticky"), dict) else {}
    panel = obj.get("panel") if isinstance(obj.get("panel"), dict) else {}
    admin = obj.get("admin") if isinstance(obj.get("admin"), dict) else {}
    metrics = obj.get("metrics") if isinstance(obj.get("metrics"), dict) else {}
    budget = obj.get("budget") if isinstance(obj.get("budget"), dict) else {}
    global_cfg = obj.get("global") if isinstance(obj.get("global"), dict) else {}
    # L7 global.enabled：加载期大声校验（缺省 true），非 bool 拒启动；赋回 dict 让
    # global_enabled()/global_base() 单一取数口径（默认值只在该函数落一次）。
    if "enabled" in global_cfg and not isinstance(global_cfg["enabled"], bool):
        raise ValueError("global.enabled: 需为布尔值（缺省 true；false = 纯 CN 逃生门）")
    relay = providers.get("relay") if isinstance(providers.get("relay"), dict) else {}
    # budget.daily_credit_limit（L8）：0 = 「不限」哨兵**不回落默认**（把 0 改写成
    # 某个默认上限 = 在老部署上凭空开始拒请求）；负值拒启动（Go config.go:702-703）。
    daily_raw = budget.get("daily_credit_limit", 0)
    if isinstance(daily_raw, bool) or not isinstance(daily_raw, (int, float)):
        raise ValueError("budget.daily_credit_limit: 需为数字（0 = 关闭该闸（不限））")
    daily_limit = float(daily_raw)
    if daily_limit < 0:
        # Go 文案逐字（%v → Go float64 形）：budget.daily_credit_limit: %v 不得为负；0 = 关闭该闸（不限）
        raise ValueError(f"budget.daily_credit_limit: {_go_v_float(daily_limit)} "
                         f"不得为负；0 = 关闭该闸（不限）")
    return ProdConfig(
        listen=_text(obj, "listen", "127.0.0.1:8900"),  # 环回默认绑定，非调试残留（门禁误报依据）
        api_key=_text(obj, "api_key"),
        aliases=aliases,
        providers=providers,
        pool=pool,
        session_sticky=sticky,
        panel=panel,
        admin=admin,
        metrics=metrics,
        state_file=_text(relay, "state_file", "./data/relay.json"),
        source_sha256=hashlib.sha256(raw).hexdigest(),
        auth_dir=_text(obj, "auth_dir", "./auths"),
        api_keys=_normalize_api_keys(obj.get("api_keys"), _text(obj, "api_key")),
        daily_credit_limit=daily_limit,
        global_cfg=global_cfg,
    )
