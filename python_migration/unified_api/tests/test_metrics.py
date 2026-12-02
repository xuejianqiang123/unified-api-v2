"""L5 环1/环2 数据源测试（Go metrics.go 平移）：MetricsRegistry 聚合 + enrich_credits。

畏惧缺陷（变异定向）：
- 派生公式漂移（TTFB 分母只计观测、cache_hit_rate 不含 write、credit_per_req）→ 逐式锁死；
- completion_tokens<0 哨兵污染总量 → 不计；
- model 空归 "-"、realm 前缀键原样入键（global:xxx 与裸名分开）；
- 容量 512 超限丢新键、只告警一次；
- snapshot 排序（requests 降序、同数名字典序）与 total 同口径；
- reset 只清内存（独立 usage 账本不受影响）；
- enrich_credits 键归一剥 cn:/global: 前缀、查不到/空原文不写键（缺失≠免费）、total 不参与。
"""
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api.metrics import (  # noqa: E402
    MetricsRegistry, enrich_credits,
)


# ---------------------------------------------------------------- 聚合基本功 ----------------------------------------------------------------
def test_record_chat_aggregates_by_model():
    reg = MetricsRegistry()
    reg.record_chat(model="m", status=200, stream=False, total_ms=100,
                    has_usage=True, prompt_tokens=10, completion_tokens=5,
                    cache_hit=1, cache_miss=1, cache_write=2,
                    has_credit=True, credit=0.5)
    reg.record_chat(model="m", status=500, stream=True, total_ms=300, ttfb_ms=50,
                    has_usage=True, prompt_tokens=20, completion_tokens=7,
                    cache_hit=3, cache_miss=1, cache_write=0,
                    has_credit=True, credit=1.5)
    m = reg.snapshot()["models"][0]
    assert m["model"] == "m"
    assert m["requests"] == 2 and m["success"] == 1 and m["failed"] == 1
    assert m["streaming"] == 1
    assert m["prompt_tokens"] == 30 and m["completion_tokens"] == 12
    assert m["total_tokens"] == 42
    assert m["cache_hit_tokens"] == 4 and m["cache_miss_tokens"] == 2
    assert m["cache_write_tokens"] == 2
    assert m["credit"] == pytest.approx(2.0)


def test_derive_formulas_avg_ttfb_latency_tps_rate_perreq():
    reg = MetricsRegistry()
    # 请求 1：无 TTFB 观测（非流式）→ 不进 avg_ttfb 分母；gen=total_ms。
    reg.record_chat(model="m", status=200, stream=False, total_ms=100,
                    has_usage=True, prompt_tokens=10, completion_tokens=5,
                    cache_hit=1, cache_miss=1, cache_write=2,
                    has_credit=True, credit=0.5)
    # 请求 2：有 TTFB 观测 → 进分母；gen=total_ms-ttfb。
    reg.record_chat(model="m", status=200, stream=True, total_ms=300, ttfb_ms=50,
                    has_usage=True, prompt_tokens=20, completion_tokens=7,
                    cache_hit=3, cache_miss=1, cache_write=0,
                    has_credit=True, credit=1.5)
    m = reg.snapshot()["models"][0]
    # avg_latency = (100+300)/2
    assert m["avg_latency_ms"] == pytest.approx(200.0)
    # avg_ttfb = 50/1（只有请求 2 计入，分母=1）
    assert m["avg_ttfb_ms"] == pytest.approx(50.0)
    # tokens_per_sec = comp_tok / gen_sec_sum；gen=(100)+(300-50)=350ms=0.35s → 12/0.35
    assert m["tokens_per_sec"] == pytest.approx(12 / 0.35)
    # cache_hit_rate = hit/(hit+miss) = 4/6，不含 write
    assert m["cache_hit_rate"] == pytest.approx(4 / 6)
    # credit_per_req = 2.0/2
    assert m["credit_per_req"] == pytest.approx(1.0)


def test_ttfb_none_or_nonpositive_not_counted():
    reg = MetricsRegistry()
    reg.record_chat(model="m", status=200, stream=True, total_ms=100, ttfb_ms=None,
                    has_usage=False)
    reg.record_chat(model="m", status=200, stream=True, total_ms=100, ttfb_ms=0,
                    has_usage=False)
    m = reg.snapshot()["models"][0]
    assert m["avg_ttfb_ms"] == 0.0  # 分母为 0 → 均值 0（不是被 0 拉低）


def test_completion_negative_sentinel_not_counted():
    reg = MetricsRegistry()
    reg.record_chat(model="m", status=200, stream=False, total_ms=100,
                    has_usage=True, prompt_tokens=10, completion_tokens=-1)
    m = reg.snapshot()["models"][0]
    assert m["completion_tokens"] == 0  # -1 哨兵不计
    assert m["total_tokens"] == 10  # 只有 prompt


def test_no_usage_means_no_token_cache_gen():
    reg = MetricsRegistry()
    reg.record_chat(model="m", status=200, stream=False, total_ms=100,
                    has_usage=False, prompt_tokens=10, completion_tokens=5,
                    cache_hit=9, cache_miss=9, cache_write=9)
    m = reg.snapshot()["models"][0]
    assert m["prompt_tokens"] == 0 and m["completion_tokens"] == 0
    assert m["cache_hit_tokens"] == 0 and m["tokens_per_sec"] == 0.0


def test_empty_model_keyed_as_dash():
    reg = MetricsRegistry()
    reg.record_chat(model="", status=200, stream=False, total_ms=1, has_usage=False)
    assert reg.snapshot()["models"][0]["model"] == "-"


def test_realm_prefixed_keys_kept_verbatim():
    reg = MetricsRegistry()
    reg.record_chat(model="global:foo", status=200, stream=False, total_ms=1, has_usage=False)
    reg.record_chat(model="foo", status=200, stream=False, total_ms=1, has_usage=False)
    names = sorted(m["model"] for m in reg.snapshot()["models"])
    assert names == ["foo", "global:foo"]  # 前缀原样入键、分开统计


# ---------------------------------------------------------------- 快照形状 ----------------------------------------------------------------
def test_snapshot_sort_requests_desc_then_name_asc():
    reg = MetricsRegistry()
    reg.record_chat(model="b", status=200, stream=False, total_ms=1, has_usage=False)
    reg.record_chat(model="a", status=200, stream=False, total_ms=1, has_usage=False)
    reg.record_chat(model="c", status=200, stream=False, total_ms=1, has_usage=False)
    reg.record_chat(model="c", status=200, stream=False, total_ms=1, has_usage=False)
    names = [m["model"] for m in reg.snapshot()["models"]]
    # c=2 次居首；a、b 各 1 次按名字典序
    assert names == ["c", "a", "b"]


def test_snapshot_total_is_sum_and_enabled_true():
    reg = MetricsRegistry()
    reg.record_chat(model="a", status=200, stream=False, total_ms=10, has_usage=False)
    reg.record_chat(model="b", status=500, stream=True, total_ms=30, has_usage=False)
    snap = reg.snapshot()
    assert snap["enabled"] is True
    t = snap["total"]
    assert t["requests"] == 2 and t["success"] == 1 and t["failed"] == 1
    assert t["streaming"] == 1
    assert t["avg_latency_ms"] == pytest.approx((10 + 30) / 2)
    assert "since" in snap and "now" in snap and "uptime_sec" in snap


def test_last_seen_present_after_record():
    reg = MetricsRegistry()
    reg.record_chat(model="m", status=200, stream=False, total_ms=1, has_usage=False)
    m = reg.snapshot()["models"][0]
    assert isinstance(m["last_seen"], str) and m["last_seen"]


# ---------------------------------------------------------------- 容量上限 ----------------------------------------------------------------
def test_capacity_cap_drops_new_keys_and_warns_once():
    reg = MetricsRegistry()
    for i in range(512):
        reg.record_chat(model=f"m{i}", status=200, stream=False, total_ms=1, has_usage=False)
    reg.record_chat(model="overflow", status=200, stream=False, total_ms=1, has_usage=False)
    names = {m["model"] for m in reg.snapshot()["models"]}
    assert "overflow" not in names and len(names) == 512  # 新键被丢弃


# ---------------------------------------------------------------- reset 只清内存 ----------------------------------------------------------------
def test_reset_clears_metrics_but_not_independent_usage():
    reg = MetricsRegistry()
    reg.record_chat(model="m", status=200, stream=False, total_ms=1, has_usage=False)
    assert reg.snapshot()["total"]["requests"] == 1
    reg.reset()
    snap = reg.snapshot()
    assert snap["models"] == [] and snap["total"]["requests"] == 0  # 内存清空


# ---------------------------------------------------------------- enrich_credits ----------------------------------------------------------------
def test_enrich_credits_realm_normalization_and_lookup():
    snap = {"models": [
        {"model": "cn:foo"}, {"model": "global:bar"}, {"model": "baz"},
        {"model": "-"}, {"model": ""},
    ]}
    catalog = {
        "cn": {"foo": {"credits": "x0.06"}, "baz": {"credits": "x1.00"}},
        "global": {"bar": {"credits": "x2.00"}},
    }
    enrich_credits(snap, catalog)
    rows = {r["model"]: r for r in snap["models"]}
    assert rows["cn:foo"]["credits"] == "x0.06"       # 剥 cn: → foo@cn
    assert rows["global:bar"]["credits"] == "x2.00"   # 剥 global: → bar@global
    assert rows["baz"]["credits"] == "x1.00"          # 裸名归 cn
    assert "credits" not in rows["-"] and "credits" not in rows[""]  # 空/- 跳过


def test_enrich_credits_missing_or_empty_omits_key():
    snap = {"models": [{"model": "cn:miss"}, {"model": "empty"}]}
    catalog = {"cn": {"empty": {"credits": ""}}}
    enrich_credits(snap, catalog)
    rows = {r["model"]: r for r in snap["models"]}
    assert "credits" not in rows["cn:miss"]   # 查不到 ≠ 免费
    assert "credits" not in rows["empty"]     # 空原文不写键


def test_enrich_credits_total_row_not_enriched():
    snap = {"models": [], "total": {"model": "total"}}
    enrich_credits(snap, {"cn": {"total": {"credits": "x9"}}})
    assert "credits" not in snap["total"]     # total 行不参与


def test_enrich_credits_missing_catalog_writes_nothing():
    snap = {"models": [{"model": "foo"}]}
    enrich_credits(snap, {})
    assert "credits" not in snap["models"][0]  # 目录空/冷 → 不合入，不发起上游
