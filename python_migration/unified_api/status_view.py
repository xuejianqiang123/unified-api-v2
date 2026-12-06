"""/status 公共键兼容层的 Go 键面（G18）：handler_status.go + entry.go 逐键平移。

修法=公共键兼容层：Go 键 + Python 既有键**并存**（形状替换非单向删减）——本模块
只产 Go 键块，既有 ok/mode/config/relay/… 由 prod_gateway 原样保留合并。

键面（handler_status.go:55-89 源码逐键）：accounts（=Pool.List() 行形）/ total /
healthy / cooling / disabled / in_flight_full / realm_totals{cn,global:五键} /
sticky_sessions（StickyCount，迁移库未接线→0）/ redis_mode（空→"noop"）/
cost_explore{events_total, per_model:"realm|model"→RFC3339} /
daily_budget{used, limit, rejected, day:cstDay}（L8 真值经 daily 注入；未注入 → 恒零值
如实）/ task_ledger（未接线**不写键**）/ providers（providerStatus，非空才写）。

accounts[] 行形（entry.go:34-120 Go Status）投影规则：
- **time quirk**（entry.go:97-100 注释自证）：非指针 time.Time + omitempty **不省略**，
  零值序列化 "0001-01-01T00:00:00Z"——until/last_success/last_err/degrade_until/
  breaker_until 恒出；只有指针（cred_written_at/refresh_ok_at）才真省略：
  cred_written_at 迁移库无台账（Go nil 同）→ 不写键；refresh_ok_at 未观测到 → 不写键。
- 其余 omitempty：str/float/int/切片 零值省略；bool 与 credits/consecutive_fails/
  in_flight/breaker_fails/refresh_fail_streak/session_dead_fails/needs_relogin 恒出。
- 行内 rate_limited_models 行 {model, until(quirk 恒出), reset_at(quirk 恒出), reason?}；
  model_costs 行 {model, cost_per_1k, last_seen(恒出), samples?}。

数据源（G18 装配）：账号池由 prod_server 注入 build_prod_app（account_pool，可选；
None → 空池诚实零值：accounts:[] 与计数全 0）。cost_explore 走 pool.explore_last/
cost_explore_events **真数据**；explore_last 键内 \\x1f 分隔符输出为 "|"（Go
CostExploreStatus 同款）。providers 块对齐 Go providerStatus（unified.go:564-685）：
workbuddy 恒出、doubao 恒出（无健康数——未知≠0 健康）、trae 出现于接线时（迁移库
无 TraeAdmin ping，R1 残余→仅别名归属，不带健康数）、relay 出现于号池注入时。
"""
# 安全说明（门禁误报依据）：本模块非路由文件（E08 误报）——纯投影/格式化函数，
# 无任何 HTTP 端点与请求入参；/status 全部入口鉴权由 prod_gateway withAuth
# （Bearer 门禁）统一覆盖，投影层不自带鉴权是分层设计（路由层之下）。
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from python_migration.unified_api import prod_config, prod_dispatch
# 时间序列化单实现：relay._go_time（Go time.Time.MarshalJSON RFC3339Nano 形状，
# state 往返 golden 在钉；零值 → ZERO_TIME=0001-01-01T00:00:00Z）。
from python_migration.unified_api.relay import ZERO_TIME as GO_ZERO_TIME
from python_migration.unified_api.relay import _go_time as go_time
# cst_day canonical 在 budget.py（L8）；此处 re-export 保旧 import 路径（G18 调用面）。
from python_migration.unified_api.budget import cst_day

__all__ = ["GO_ZERO_TIME", "go_time", "go_account_row", "build_go_status",
           "provider_status", "cst_day"]


def _put_opt(out: dict[str, Any], key: str, v: Any) -> None:
    """Go omitempty 语义：str/int/切片 零值省略（bool 不走本函数——恒出）。"""
    if v is None or v == "" or v == 0 or v == []:
        return
    out[key] = v


# 安全说明（门禁误报依据）：E08 误报——r.get 是字典取值，被 ROUTE_DEF 误配为
# 路由定义；本文件纯视图构建零路由，/status 鉴权由 prod_gateway withAuth 统一
# 覆盖（非公开路径，Bearer 401 fail-closed）。E29 同为标识符子串误报。
def _go_rate_limited_row(r: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"model": r.get("model", "")}
    # RateLimitedModel.Until/ResetAt 均为非指针 time.Time → quirk 恒出。
    out["until"] = r.get("until", GO_ZERO_TIME)
    out["reset_at"] = r.get("reset_at", GO_ZERO_TIME)
    _put_opt(out, "reason", r.get("reason"))
    return out


def _go_model_cost_row(r: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "model": r.get("model", ""),
        "cost_per_1k": r.get("cost_per_1k", 0),
        # ModelCostStatus.LastSeen 非指针无 omitempty → 恒出。
        "last_seen": r.get("last_seen", GO_ZERO_TIME),
    }
    _put_opt(out, "samples", r.get("samples"))
    return out


def go_account_row(row: dict[str, Any]) -> dict[str, Any]:
    """pool 状态行 → Go Status 序列化形状（entry.go 字段序 + omitempty/time quirk）。"""
    out: dict[str, Any] = {"uid": row.get("uid", "")}
    for key in ("realm", "groups", "nickname", "priority"):
        _put_opt(out, key, row.get(key))
    out["credits"] = row.get("credits", 0)
    out["cooling"] = bool(row.get("cooling"))
    _put_opt(out, "cool_kind", row.get("cool_kind"))
    _put_opt(out, "cool_remaining_sec", row.get("cool_remaining_sec"))
    out["until"] = row.get("until") or GO_ZERO_TIME          # quirk 恒出
    _put_opt(out, "reason", row.get("reason"))
    _put_opt(out, "soft_streak", row.get("soft_streak"))
    rlm = [_go_rate_limited_row(r) for r in row.get("rate_limited_models") or []]
    if rlm:
        out["rate_limited_models"] = rlm
    mc = [_go_model_cost_row(r) for r in row.get("model_costs") or []]
    if mc:
        out["model_costs"] = mc
    out["disabled"] = bool(row.get("disabled"))
    _put_opt(out, "disabled_reason", row.get("disabled_reason"))
    out["manual_disabled"] = bool(row.get("manual_disabled"))
    _put_opt(out, "manual_reason", row.get("manual_reason"))
    _put_opt(out, "success_count", row.get("success_count"))
    _put_opt(out, "err_total", row.get("err_total"))
    out["last_success"] = row.get("last_success") or GO_ZERO_TIME  # quirk 恒出
    out["last_err"] = row.get("last_err") or GO_ZERO_TIME          # quirk 恒出
    out["consecutive_fails"] = row.get("consecutive_fails", 0)
    out["degrade_until"] = row.get("degrade_until") or GO_ZERO_TIME  # quirk 恒出
    out["in_flight"] = row.get("in_flight", 0)
    out["breaker_fails"] = row.get("breaker_fails", 0)
    out["breaker_until"] = row.get("breaker_until") or GO_ZERO_TIME  # quirk 恒出
    _put_opt(out, "token_expires_at", row.get("token_expires_at"))
    out["token_expired"] = bool(row.get("token_expired"))
    # cred_written_at：迁移库 Entry 无此台账（Go *time.Time nil 同）→ 不写键。
    if row.get("refresh_ok_at"):  # 指针语义：未观测到 → 不写键
        out["refresh_ok_at"] = row["refresh_ok_at"]
    out["refresh_fail_streak"] = row.get("refresh_fail_streak", 0)
    out["session_dead_fails"] = row.get("session_dead_fails", 0)
    out["needs_relogin"] = bool(row.get("needs_relogin"))
    _put_opt(out, "last_refresh_err", row.get("last_refresh_err"))
    return out


def _five(c: dict[str, int]) -> dict[str, int]:
    """Go countsMapFrom：RealmHealth 五元组（扩展计数不进 realm_totals）。"""
    return {"total": c.get("total", 0), "healthy": c.get("healthy", 0),
            "cooling": c.get("cooling", 0), "disabled": c.get("disabled", 0),
            "in_flight_full": c.get("in_flight_full", 0)}


def provider_status(cfg: prod_config.ProdConfig, *, account_pool: Any = None,
                    relay_pool: Any = None, trae_wired: bool = False) -> dict[str, Any]:
    """Go providerStatus（unified.go:564-685）：别名归属 + 各家健康度。

    aliases 口径同 Go：公共别名（多候选）计入每家 aliases_public、独占计入
    aliases_own。未配置/未接线的 provider 不出现；无别名 → 空表（调用方不写键）。
    """
    if not prod_config.model_ids(cfg):
        return {}
    public: dict[str, int] = {}
    own: dict[str, int] = {}
    for a in cfg.aliases.values():
        if not isinstance(a, dict):
            continue
        seen = {p for p in prod_dispatch.candidates(a) if p}
        if len(seen) == 1:
            own[next(iter(seen))] = own.get(next(iter(seen)), 0) + 1
        elif len(seen) > 1:
            for p in seen:
                public[p] = public.get(p, 0) + 1

    def stat(p: str) -> dict[str, int]:
        pub, o = public.get(p, 0), own.get(p, 0)
        return {"aliases": pub + o, "aliases_public": pub, "aliases_own": o}

    out: dict[str, Any] = {}
    # workbuddy：恒出（本地号池健康度）。
    wbs = stat("workbuddy")
    wt = account_pool.counts("") if account_pool is not None else {}
    wbs["healthy"] = wt.get("healthy", 0)
    wbs["total"] = wt.get("total", 0)
    out["workbuddy"] = wbs
    # doubao：恒出（别名归属）；健康数未接线（未知不等于 0 健康，Go DoubaoHealth==nil 同）。
    out["doubao"] = stat("doubao")
    # trae：接线才出现（Go TraeChat/TraeAdmin!=nil 门）。迁移库无 TraeAdmin ping
    # （R1 残余）→ 仅别名归属，不带健康数/base_url。
    if trae_wired:
        out["trae"] = stat("trae")
    # relay：号池注入才出现；enabled=providers.relay.enabled（分发开关，与号池健康独立）。
    if relay_pool is not None:
        item: dict[str, Any] = stat("relay")
        relay_cfg = cfg.providers.get("relay") if isinstance(cfg.providers.get("relay"), dict) else {}
        item["enabled"] = bool(relay_cfg.get("enabled"))
        healthy, total = relay_pool.health()
        item["healthy"] = healthy
        item["total"] = total
        out["relay"] = item
    return out


def build_go_status(cfg: prod_config.ProdConfig, *, account_pool: Any = None,
                    relay_pool: Any = None, trae_wired: bool = False,
                    daily: Any = None,
                    task_ledger: Any = None) -> dict[str, Any]:
    """Go /status 键块（handler_status.go:35-91）。account_pool=None → 空池诚实零值。

    daily（L8 budget.DailyBudget|None）：注入 → daily_budget 取 snapshot 真值
    （Go handler_status.go:74-79 同位）；None → 恒零值如实。
    task_ledger（taskledger.Store|None）：注入 → task_ledger 键块写 runs/retry
    （Go taskLedgerStatus 同形）；None → 不写键（Go nil 同）。
    """
    rows = account_pool.list_status() if account_pool is not None else []
    c_all = account_pool.counts("") if account_pool is not None else {}
    c_cn = account_pool.counts("cn") if account_pool is not None else {}
    c_gl = account_pool.counts("global") if account_pool is not None else {}
    events = getattr(account_pool, "cost_explore_events", 0) if account_pool is not None else 0
    explore_last = getattr(account_pool, "explore_last", {}) if account_pool is not None else {}
    # 键内 \x1f 分隔符输出为 "|"（Go CostExploreStatus 同款，JSON 安全可读）。
    per_model = {k.replace("\x1f", "|"): go_time(v) for k, v in explore_last.items()}
    now = account_pool.clock.now() if account_pool is not None else datetime.now(timezone.utc)
    if daily is not None:
        used, limit, rejected = daily.snapshot()
        daily_block = {"used": used, "limit": limit, "rejected": rejected,
                       "day": cst_day(now)}  # Go handler_status.go:74-79：day=cstDay(Now)
    else:
        daily_block = {"used": 0, "limit": 0, "rejected": 0, "day": cst_day(now)}
    body: dict[str, Any] = {
        "accounts": [go_account_row(r) for r in rows],
        "total": c_all.get("total", 0),
        "healthy": c_all.get("healthy", 0),
        "cooling": c_all.get("cooling", 0),
        "disabled": c_all.get("disabled", 0),
        "in_flight_full": c_all.get("in_flight_full", 0),
        "realm_totals": {"cn": _five(c_cn), "global": _five(c_gl)},
        "sticky_sessions": 0,  # StickyCount 未接线（迁移库无粘性会话台账）
        "redis_mode": "noop",  # 未接线（空→"noop"，Go handler_status.go:41-44 同）
        "cost_explore": {"events_total": events, "per_model": per_model},
        "daily_budget": daily_block,
    }
    if task_ledger is not None:
        runs = task_ledger.Runs()
        retry = task_ledger.RetryStates()
        body["task_ledger"] = {
            "runs": {k: v.as_dict() for k, v in runs.items()},
            "retry": {k: v.as_dict() for k, v in retry.items()},
        }
    ps = provider_status(cfg, account_pool=account_pool, relay_pool=relay_pool,
                         trae_wired=trae_wired)
    if ps:
        body["providers"] = ps
    return body
