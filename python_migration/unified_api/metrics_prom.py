"""Prometheus 文本格式指标导出（L5 环4，Go metrics_prom.go 平移）：GET /metrics 载荷。

设计要点（metrics_prom.go 文件头逐条）：
- **零第三方依赖**：手写 Prometheus 0.0.4 text exposition，只用标准库
  （派单口径：字符串拼接即可，别引依赖）。
- **零新增累加器**：所有指标在 scrape 时刻**现算**——请求维度复用
  :meth:`metrics.MetricsRegistry.snapshot`（单一埋点产物），账号池维度走
  ``account_pool.counts()``（只读现算），不维护第二份状态。
- **零新增上游请求**：全部读进程内状态，scrape 不触发任何网络调用。
- **确定性输出**：模型按字典序、realm/state 按固定序，同一状态下两次抓取
  逐字节相等（对稳定输出的既有要求）。
- **不暴露高基数维度**：模型维度标签来自客户端/上游（有界目录）；账号维度用
  uid **前 8 位**（Go logfmt.UID8 同一口径）。输出不含凭证、token、会话键。

家族面（Go 23 家族中迁移库有数据源的）：池维度 4 + cost_explore 1 + since 1 +
请求/模型 9 + 账号凭证 3；waf（无状态）、任务台账（未接线）、凭证文件 mtime
（无台账）三处**诚实缺省不输出**——序列缺失比输出假 0 诚实（Go「不补 0 时刻的
占位序列」同旨）。
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Iterable, Sequence

__all__ = ["write_prom_metrics"]

# wb2api_pool_accounts 的 state 维度固定顺序（Go promPoolStates :43-46）。
_PROM_POOL_STATES = (
    "healthy", "cooling", "disabled", "in_flight_full",
    "breaker", "degraded", "manual_disabled", "model_cooled",
)
# realm 导出顺序固定 cn → global → all（Go promRealms :33-40；label, realm 谓词）。
_PROM_REALMS = (("cn", "cn"), ("global", "global"), ("all", ""))


class _Writer:
    """极简 text exposition 写入器（Go promWriter :67-119 平移）。

    seen 保证每个指标家族恰好写一次 HELP/TYPE——Prometheus 解析器对重复的
    HELP/TYPE 会报错，而本模块按「家族 → 逐样本」顺序输出，不去重会重复写。
    """

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.seen: set[str] = set()

    def family(self, name: str, help_text: str, typ: str) -> None:
        if name in self.seen:
            return
        self.seen.add(name)
        self.parts.append(f"# HELP {name} {_escape_help(help_text)}\n")
        self.parts.append(f"# TYPE {name} {typ}\n")

    def sample(self, name: str, value: float, *labels: str) -> None:
        """labels 是扁平的 name,value 序列（如 "realm","cn"）；为空不输出花括号。"""
        buf = name
        if labels:
            pairs = []
            for i in range(0, len(labels) - 1, 2):
                pairs.append(f'{labels[i]}="{_escape_label(labels[i + 1])}"')
            buf += "{" + ",".join(pairs) + "}"
        buf += " " + _format_value(value) + "\n"
        self.parts.append(buf)

    def text(self) -> str:
        return "".join(self.parts)


def _escape_help(s: str) -> str:
    """HELP 文本转义：反斜杠与换行（Prometheus 规范只要求这两个）。"""
    return s.replace("\\", "\\\\").replace("\n", "\\n")


def _escape_label(s: str) -> str:
    """label 值转义：反斜杠、双引号、换行（模型名可能来自客户端，不转义会写出非法 exposition）。"""
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_value(v: float) -> str:
    """数值格式化（Go formatPromValue :139-148）：整数形态不带小数点，非有限值按约定。"""
    if math.isnan(v):
        return "NaN"
    if math.isinf(v):
        return "+Inf" if v > 0 else "-Inf"
    f = float(v)
    if f.is_integer() and abs(f) < 1e16:
        return str(int(f))
    return repr(f)


def _bool_value(b: bool) -> float:
    return 1.0 if b else 0.0


def _unix_of(ts: str | float | int | None) -> float:
    """RFC3339 字符串/数值 → Unix 秒（0 = 无值）。stats.since 是 go_time 字符串。"""
    if ts is None:
        return 0.0
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        s = str(ts).replace("Z", "+00:00")
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return 0.0


# 安全说明（门禁误报依据）：E29 误报——纯函数文本渲染零端点；命中是 docstring
# 散文引号跨段、标识符子串被正则截为敏感端点串（本文件无任何路由定义）。
def write_prom_metrics(snap: dict[str, Any], *,
                       realms: Sequence[tuple[str, dict[str, int]]] = (),
                       sticky_sessions: int = 0,
                       cost_explore_events: int = 0,
                       creds: Iterable[dict[str, Any]] = ()) -> str:
    """生成完整 exposition 文本。纯函数（无 IO、无时间读取），便于固定输入逐行断言。

    snap：metrics.MetricsRegistry.snapshot() 载荷（请求/模型维度 + since）。
    realms：[(label, counts)]，counts 为 account_pool.counts(realm) 十一键形；
    creds：账号凭证样本（{account, realm, expires_at_unix, fail_streak, needs_relogin}），
    label=uid 前 8 位由调用方截好。无数据源的家族**不输出**（不造 0）。
    """
    w = _Writer()

    # ---------- 账号池（realm 维度） ----------
    if realms:
        w.family("wb2api_pool_accounts_total",
                 "账号池内该 realm 的账号总数（realm=all 为全池）。", "gauge")
        for label, counts in realms:
            w.sample("wb2api_pool_accounts_total", float(counts.get("total", 0)),
                     "realm", label)

        w.family("wb2api_pool_accounts",
                 "账号池按 realm 与状态分解的账号数。状态维度是原因分解而非互斥分类："
                 "熔断/降权号同时计入 cooling；manual_disabled 是 disabled 的子集；"
                 "model_cooled 与账号级健康正交（该号对触发模型不可用、对其他模型仍可选）。",
                 "gauge")
        for label, counts in realms:
            for st in _PROM_POOL_STATES:
                w.sample("wb2api_pool_accounts", float(counts.get(st, 0)),
                         "realm", label, "state", st)

        w.family("wb2api_pool_in_flight", "该 realm 各账号在途请求数之和。", "gauge")
        for label, counts in realms:
            w.sample("wb2api_pool_in_flight", float(counts.get("in_flight", 0)),
                     "realm", label)

    w.family("wb2api_sticky_sessions", "当前会话粘性绑定数（粘性未启用时恒 0）。", "gauge")
    w.sample("wb2api_sticky_sessions", float(sticky_sessions))

    w.family("wb2api_cost_explore_events_total",
             "costTier 条件探索累计触发次数。", "counter")
    w.sample("wb2api_cost_explore_events_total", float(cost_explore_events))

    # 任务台账家族（wb2api_task_*）：迁移库 task_ledger 未接线 → 无序列不输出
    # （Go「只为跑过至少一轮的任务输出序列，不补 0 时刻的占位序列」同旨）。

    since = _unix_of(snap.get("since"))
    w.family("wb2api_stats_since_timestamp_seconds",
             "请求统计聚合的起点（进程启动或上次 /v1/stats/reset）的 Unix 秒。"
             "计数器随该点重置，看板据此识别 resets。", "gauge")
    w.sample("wb2api_stats_since_timestamp_seconds", since)

    # ---------- 请求 / 模型 ----------
    total = snap.get("total") or {}
    w.family("wb2api_requests_total", "网关累计处理的 chat 请求数。", "counter")
    w.sample("wb2api_requests_total", float(total.get("success", 0)), "status", "success")
    w.sample("wb2api_requests_total", float(total.get("failed", 0)), "status", "failed")

    # snap.models 按请求数降序（面板默认序）；此处重排为字典序，保证输出稳定。
    models = sorted(snap.get("models") or [], key=lambda m: str(m.get("model", "")))

    w.family("wb2api_model_requests_total", "按模型与结果累计的 chat 请求数。", "counter")
    for m in models:
        w.sample("wb2api_model_requests_total", float(m.get("success", 0)),
                 "model", str(m.get("model", "")), "status", "success")
        w.sample("wb2api_model_requests_total", float(m.get("failed", 0)),
                 "model", str(m.get("model", "")), "status", "failed")

    w.family("wb2api_model_requests_streaming_total", "按模型累计的流式请求数。", "counter")
    for m in models:
        w.sample("wb2api_model_requests_streaming_total", float(m.get("streaming", 0)),
                 "model", str(m.get("model", "")))

    w.family("wb2api_model_tokens_total",
             "按模型与类型累计的 token 数（仅采信上游 usage，缺失不计）。", "counter")
    for m in models:
        w.sample("wb2api_model_tokens_total", float(m.get("prompt_tokens", 0)),
                 "model", str(m.get("model", "")), "type", "prompt")
        w.sample("wb2api_model_tokens_total", float(m.get("completion_tokens", 0)),
                 "model", str(m.get("model", "")), "type", "completion")

    w.family("wb2api_model_cache_tokens_total", "按模型与缓存类型累计的 token 数。", "counter")
    for m in models:
        w.sample("wb2api_model_cache_tokens_total", float(m.get("cache_hit_tokens", 0)),
                 "model", str(m.get("model", "")), "type", "hit")
        w.sample("wb2api_model_cache_tokens_total", float(m.get("cache_miss_tokens", 0)),
                 "model", str(m.get("model", "")), "type", "miss")
        w.sample("wb2api_model_cache_tokens_total", float(m.get("cache_write_tokens", 0)),
                 "model", str(m.get("model", "")), "type", "write")

    w.family("wb2api_model_credit_total", "按模型累计的上游积分消耗（usage.credit）。", "counter")
    for m in models:
        w.sample("wb2api_model_credit_total", float(m.get("credit", 0.0)),
                 "model", str(m.get("model", "")))

    w.family("wb2api_model_avg_ttfb_seconds",
             "按模型的首字节平均耗时（仅成功且有观测的请求计入分母）。", "gauge")
    for m in models:
        w.sample("wb2api_model_avg_ttfb_seconds", float(m.get("avg_ttfb_ms", 0.0)) / 1000,
                 "model", str(m.get("model", "")))

    w.family("wb2api_model_avg_latency_seconds", "按模型的端到端平均耗时。", "gauge")
    for m in models:
        w.sample("wb2api_model_avg_latency_seconds", float(m.get("avg_latency_ms", 0.0)) / 1000,
                 "model", str(m.get("model", "")))

    w.family("wb2api_model_tokens_per_second",
             "按模型的生成吞吐（completion token / 纯生成秒数）。", "gauge")
    for m in models:
        w.sample("wb2api_model_tokens_per_second", float(m.get("tokens_per_sec", 0.0)),
                 "model", str(m.get("model", "")))

    # ---------- 账号凭证健康（逐账号，uid 前 8 位） ----------
    #
    # 破例加 per-account 标签（Go :308-317 理由同款）：账号池是人工维护的有限
    # 小集合，基数有界；标签取 uid 前 8 位，足以定位是哪个号、不足以反推完整 uid。
    # 换来的是账号级告警能力（「某号凭证续期连续失败 N 次」只能逐账号观测）。
    cred_rows = sorted(creds, key=lambda c: str(c.get("account", "")))
    if cred_rows:
        w.family("wb2api_account_token_expires_seconds",
                 "该账号 access token 的到期时刻（Unix 秒）。缺失=无 expiry 信息。"
                 "到期≠不可用：请求前会自动续期。判「不可用」请看 needs_relogin / 池状态。",
                 "gauge")
        for c in cred_rows:
            exp = float(c.get("expires_at_unix") or 0)
            if exp > 0:
                w.sample("wb2api_account_token_expires_seconds", exp,
                         "account", str(c.get("account", "")), "realm", str(c.get("realm", "")))

        # wb2api_account_credential_last_refresh_seconds（凭证文件 mtime）：
        # 迁移库无凭证文件台账（G18 cred_written_at 同源缺省）→ 不输出，不造 0。

        w.family("wb2api_account_refresh_fail_streak",
                 "该账号连续续期失败次数（成功即清零）。>0 时优先查上游连通性与凭证有效性。",
                 "gauge")
        for c in cred_rows:
            w.sample("wb2api_account_refresh_fail_streak",
                     float(c.get("fail_streak", 0)),
                     "account", str(c.get("account", "")), "realm", str(c.get("realm", "")))

        w.family("wb2api_account_needs_relogin",
                 "该账号是否只能靠重新登录恢复（1=refresh token 已失效，软件无法自愈）。"
                 "这是唯一必须人工介入的账号状态，应作为最高优先级告警。", "gauge")
        for c in cred_rows:
            w.sample("wb2api_account_needs_relogin",
                     _bool_value(bool(c.get("needs_relogin"))),
                     "account", str(c.get("account", "")), "realm", str(c.get("realm", "")))

    return w.text()
