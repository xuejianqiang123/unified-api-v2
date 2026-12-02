"""请求统计聚合（L5 环1/环2 数据源，Go metrics.go 平移）：/v1/stats 的内存累加表。

设计要点（metrics.go 文件头逐条）：
- **单一埋点**：唯一写入口是 :func:`MetricsRegistry.record_chat`（Go chatStat.done()
  语义），流式/非流式/错误路径全汇于 chat_core 的 recorder 出口，不需要在每个
  return 前重复记账。
- **只采信上游 usage**：token / cache / credit 一律来自上游 usage，缺失时用
  has_usage 区分「缺观测」与「显式 0」，不做估算（与成本账本同纪律）。
- **按模型聚合**：模型名**含 realm 前缀原样入键**（global:xxx 与裸名分开统计）——
  键是请求体 model 原文（enrich_credits 的键归一负责剥前缀查目录）。
- **有界内存**：容量上限 512（Go metricsCap），超限丢弃新键并只告警一次。
- **零外部依赖**：纯内存累加，进程重启即清零（since 随注册表构造时刻）。

/v1/stats 响应形状（Go MetricsSnapshot/ModelStatPayload，metrics.go:134-176 逐键）：
顶层 {enabled, message?, since, now, uptime_sec, total, models}；
行 {model, requests, success, failed, streaming, avg_ttfb_ms, avg_latency_ms,
tokens_per_sec, prompt_tokens, completion_tokens, total_tokens, cache_hit_tokens,
cache_miss_tokens, cache_write_tokens, cache_hit_rate, credit, credit_per_req,
credits?, last_seen?}。时间键走 relay._go_time（RFC3339Nano 形，G18 单实现）。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from python_migration.unified_api.relay import _go_time as go_time

__all__ = ["MetricsRegistry", "enrich_credits"]

_METRICS_CAP = 512  # Go metricsCap：模型键容量上限，只为兜底异常模型名


@dataclass
class _ModelAcc:
    """单模型累加器（Go modelMetrics :26-44 逐字段）。"""
    requests: int = 0
    success: int = 0
    failed: int = 0
    streaming: int = 0
    ttfb_sum_ms: float = 0.0
    ttfb_count: int = 0
    lat_sum_ms: float = 0.0
    gen_sec_sum: float = 0.0
    prompt_tok: int = 0
    comp_tok: int = 0
    cache_hit: int = 0
    cache_miss: int = 0
    cache_write: int = 0
    credit: float = 0.0
    last_seen: datetime | None = None


def _derive(name: str, a: _ModelAcc) -> dict[str, Any]:
    """累加器 → 派生统计行（Go deriveModelStat :227-262 逐式）。

    credits/last_seen 为可选键（omitempty）：credits 由 enrich_credits 出口合入；
    last_seen 仅观测到过才写（Go 指针 omitempty 真省略语义）。
    """
    out: dict[str, Any] = {
        "model": name,
        "requests": a.requests, "success": a.success, "failed": a.failed,
        "streaming": a.streaming,
        "avg_ttfb_ms": (a.ttfb_sum_ms / a.ttfb_count) if a.ttfb_count > 0 else 0.0,
        "avg_latency_ms": (a.lat_sum_ms / a.requests) if a.requests > 0 else 0.0,
        "tokens_per_sec": (float(a.comp_tok) / a.gen_sec_sum) if a.gen_sec_sum > 0 else 0.0,
        "prompt_tokens": a.prompt_tok,
        "completion_tokens": a.comp_tok,
        "total_tokens": a.prompt_tok + a.comp_tok,
        "cache_hit_tokens": a.cache_hit,
        "cache_miss_tokens": a.cache_miss,
        "cache_write_tokens": a.cache_write,
        # 命中率分母 = 命中 + 未命中（不含 write：写入是「为后续命中付的费」，
        # 计入分母会把首次请求的命中率压低，失真）。
        "cache_hit_rate": (float(a.cache_hit) / (a.cache_hit + a.cache_miss))
                          if (a.cache_hit + a.cache_miss) > 0 else 0.0,
        "credit": a.credit,
        "credit_per_req": (a.credit / a.requests) if a.requests > 0 else 0.0,
    }
    if a.last_seen is not None:
        out["last_seen"] = go_time(a.last_seen)
    return out


# 安全说明（门禁误报依据）：E29 误报——本模块纯内存聚合零 HTTP 端点；命中是
# docstring 文本（stats 路由字样）被 SENSITIVE_ROUTE 正则截为敏感端点串。
class MetricsRegistry:
    """进程内请求统计聚合表（Go metricsStore + globalMetrics 平移）。

    单实例由 build_prod_app 构造并注入统一链（单一埋点写入口 record_chat）；
    /v1/stats、/v1/stats/reset、/metrics 三端点共读同一实例。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._since = datetime.now(timezone.utc)
        self._by_model: dict[str, _ModelAcc] = {}
        self._warned = False

    def record_chat(self, *, model: str, status: int, stream: bool, total_ms: float,
                    ttfb_ms: float | None = None,
                    has_usage: bool = False, prompt_tokens: int = 0,
                    completion_tokens: int = 0, cache_hit: int = 0,
                    cache_miss: int = 0, cache_write: int = 0,
                    has_credit: bool = False, credit: float = 0.0) -> None:
        """把一次请求的观测累加进聚合表（Go recordChatMetric :63-132）。

        model 空归 "-" 键（仍计入 total，不丢观测）；completion_tokens <0 是
        「观测缺失」哨兵不计（Go :109-114 防 -1 污染总量）。
        """
        key = model or "-"
        with self._lock:
            acc = self._by_model.get(key)
            if acc is None:
                if len(self._by_model) >= _METRICS_CAP:
                    if not self._warned:
                        self._warned = True
                        # 容量超限告警一次（Go logMetricsCapWarn 同款，防刷屏）
                        import logging
                        logging.getLogger(__name__).warning(
                            "[metrics] 模型键达上限 %d，丢弃新键 model=%r（异常模型名？）",
                            _METRICS_CAP, key)
                    return
                acc = _ModelAcc()
                self._by_model[key] = acc
            acc.requests += 1
            if status == 200:
                acc.success += 1
            else:
                acc.failed += 1
            if stream:
                acc.streaming += 1
            acc.lat_sum_ms += float(total_ms)
            # TTFB 只在有观测时累加（流式首帧才有；非流式恒无观测，不计入均值分母，
            # 否则会把无观测的 0 拉低均值，失真）。
            if ttfb_ms is not None and ttfb_ms > 0:
                acc.ttfb_sum_ms += float(ttfb_ms)
                acc.ttfb_count += 1
            if has_usage:
                acc.prompt_tok += int(prompt_tokens)
                if completion_tokens > 0:
                    acc.comp_tok += int(completion_tokens)
                acc.cache_hit += int(cache_hit)
                acc.cache_miss += int(cache_miss)
                acc.cache_write += int(cache_write)
                # 生成吞吐分母：总耗时减 TTFB（纯生成时间）。TTFB 缺失退回总耗时。
                gen = float(total_ms)
                if ttfb_ms is not None and ttfb_ms > 0:
                    gen = float(total_ms) - float(ttfb_ms)
                if gen > 0:
                    acc.gen_sec_sum += gen / 1000.0
            if has_credit:
                acc.credit += float(credit)
            acc.last_seen = datetime.now(timezone.utc)

    def snapshot(self) -> dict[str, Any]:
        """当前聚合快照（Go MetricsSnapshotOf :179-224）。

        models 按请求数降序、同数按模型名字典序；total 由各模型累加（与 models
        同口径，避免两处算法分叉）。enabled 恒 true（/metrics 的注册门在配置层）。
        """
        with self._lock:
            models = [_derive(name, acc) for name, acc in self._by_model.items()]
            tot = _ModelAcc()
            for acc in self._by_model.values():
                tot.requests += acc.requests
                tot.success += acc.success
                tot.failed += acc.failed
                tot.streaming += acc.streaming
                tot.ttfb_sum_ms += acc.ttfb_sum_ms
                tot.ttfb_count += acc.ttfb_count
                tot.lat_sum_ms += acc.lat_sum_ms
                tot.gen_sec_sum += acc.gen_sec_sum
                tot.prompt_tok += acc.prompt_tok
                tot.comp_tok += acc.comp_tok
                tot.cache_hit += acc.cache_hit
                tot.cache_miss += acc.cache_miss
                tot.cache_write += acc.cache_write
                tot.credit += acc.credit
                if acc.last_seen is not None and (tot.last_seen is None
                                                  or acc.last_seen > tot.last_seen):
                    tot.last_seen = acc.last_seen
            since, now = self._since, datetime.now(timezone.utc)
        models.sort(key=lambda m: (-m["requests"], m["model"]))
        out: dict[str, Any] = {
            "enabled": True,
            "since": go_time(since),
            "now": go_time(now),
            "uptime_sec": int((now - since).total_seconds()),
            "total": _derive("total", tot),
            "models": models,
        }
        return out

    def reset(self) -> None:
        """清空聚合（/v1/stats/reset，Go ResetMetrics :265-272）：since 重置为当前时刻。

        只清进程内内存——**不碰 usage.json 账本**（台账 L5 更正句：reset 不在
        usage 链内，usage.json 是单调累计、跨 reset 继续累计）。
        """
        with self._lock:
            self._by_model = {}
            self._since = datetime.now(timezone.utc)
            self._warned = False


def enrich_credits(snap: dict[str, Any], catalog: dict[str, dict[str, str]]) -> None:
    """把积分倍率原文合入 stats 快照模型行（Go enrichCredits :290-317）。

    数据源与 /v1/models 同源的**只读目录**（catalog：bare id → {"credits": 原文}，
    realm 键 "cn"/"global" 两级）——缓存冷/目录空 → 不合入，绝不发起上游调用。
    键归一：stats 键是请求体 model 原文（含 realm 前缀）——只认精确小写
    ``cn:``/``global:`` 前缀剥离（Go resolve_model.go:19 同），其余整串为裸名归 cn；
    查不到/空原文 → 不写键（缺失≠免费，不输出 "x0.00"）。total 行不参与。
    """
    for row in snap.get("models") or []:
        raw = str(row.get("model") or "")
        if not raw or raw == "-":
            continue
        realm, bare = "cn", raw
        if raw.startswith("global:"):
            realm, bare = "global", raw[len("global:"):]
        elif raw.startswith("cn:"):
            bare = raw[len("cn:"):]
        if not bare or bare == "-":
            continue
        entry = (catalog.get(realm) or {}).get(bare)
        credits = entry.get("credits", "") if isinstance(entry, dict) else ""
        if credits:
            row["credits"] = credits
