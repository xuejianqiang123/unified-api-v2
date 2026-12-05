"""用量明细（输入/输出/缓存）判据（2026-12-05）。

现场：概览卡片只显示 token 总量，用户要求按「输入 / 输出 / 缓存」三行明细展示
（对齐设计稿：主数字 1238.3M + 明细行 输入 76.8M / 输出 4.6M / 缓存 1156.9M）。

机械纪律：
1. 三行明细之和必须等于总量——拆分口径钉死为
   新增输入 = prompt_tokens − cached_tokens、输出 = completion_tokens、缓存 = cached_tokens；
   实测 trae deepseek 146/40/186 + cached 128 → 18 + 40 + 128 = 186 成立。
2. 上游缓存字段有两种形态：新式 `prompt_tokens_details.cached_tokens`（实测 trae 用这个）、
   老式 `prompt_cache_hit_tokens`（DeepSeek 直连）。两者都要认，否则缓存行恒 0。
3. 历史累计（617M）无明细可拆——账本必须记 `detail_since` 起点，
   明细只覆盖起点之后，禁止把总量按比例反推填充（那是编造）。
4. 跨天只清 today 明细，total 明细单调不减。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import chat_core, prod_dispatch  # noqa: E402
from python_migration.unified_api.usage_stats import UsageStats  # noqa: E402

# 实测形态：trae 上游末帧（146 输入含 128 缓存 / 40 输出 / 186 总量）
SSE_TRAE_USAGE = (
    b'data: {"choices":[{"index":0,"delta":{"content":"\\u3002"},"finish_reason":null}]}\n\n'
    b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
    b'"usage":{"prompt_tokens":146,"completion_tokens":40,"total_tokens":186,'
    b'"prompt_tokens_details":{"cached_tokens":128,"cache_write_tokens":0},'
    b'"completion_tokens_details":{"reasoning_tokens":31}}}\n\n'
    b'data: [DONE]\n\n')

# 老式 DeepSeek 直连形态：prompt_cache_hit_tokens / prompt_cache_miss_tokens
SSE_LEGACY_USAGE = (
    b'data: {"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}],'
    b'"usage":{"prompt_tokens":100,"completion_tokens":20,"total_tokens":120,'
    b'"prompt_cache_hit_tokens":80,"prompt_cache_miss_tokens":20}}\n\n'
    b'data: [DONE]\n\n')


class FakeUsage:
    """捕获 add_tokens_detail 调用（证明 _observe 传的是明细而非只有总量）。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def add_tokens_detail(self, total: int, prompt: int, completion: int, cache: int) -> None:
        self.calls.append({"total": total, "prompt": prompt,
                           "completion": completion, "cache": cache})


class LegacyFakeUsage:
    """只有 add_tokens 的旧账本替身：_observe 必须回退，不得抛。"""

    def __init__(self) -> None:
        self.tokens: list[int] = []

    def add_tokens(self, tokens: int) -> None:
        self.tokens.append(tokens)


# ---------- 1. 缓存字段双形态 ----------

def test_extract_usage_reads_nested_cached_tokens():
    """新式 prompt_tokens_details.cached_tokens 必须被识别为缓存命中。"""
    u = chat_core._extract_usage(SSE_TRAE_USAGE, ())
    assert u is not None
    assert u["cache_hit"] == 128, "trae 的 cached_tokens 未被识别，缓存行会恒 0"


def test_extract_usage_keeps_legacy_cache_fields():
    """老式 prompt_cache_hit_tokens 口径不得回退（DeepSeek 直连仍用）。"""
    u = chat_core._extract_usage(SSE_LEGACY_USAGE, ())
    assert u is not None and u["cache_hit"] == 80


# ---------- 2. 明细拆分之和 == 总量 ----------

def test_detail_parts_sum_to_total():
    """机械断言：新增输入 + 输出 + 缓存 == 总量（拆分不许漏项/重复计）。"""
    u = chat_core._extract_usage(SSE_TRAE_USAGE, ())
    assert u is not None
    fresh_input = u["prompt_tokens"] - u["cache_hit"]
    assert fresh_input + u["completion_tokens"] + u["cache_hit"] == u["total_tokens"]
    assert (fresh_input, u["completion_tokens"], u["cache_hit"]) == (18, 40, 128)


# ---------- 3. 账本明细累计 ----------

def test_usage_stats_detail_accumulates():
    u = UsageStats(None)
    u.add_tokens_detail(total=186, prompt=18, completion=40, cache=128)
    u.add_tokens_detail(total=120, prompt=100, completion=20, cache=0)
    s = u.snapshot()
    assert s["today_tokens"] == 306 and s["total_tokens"] == 306
    assert s["today_prompt_tokens"] == 118 and s["total_prompt_tokens"] == 118
    assert s["today_completion_tokens"] == 60 and s["total_completion_tokens"] == 60
    assert s["today_cache_tokens"] == 128 and s["total_cache_tokens"] == 128


def test_usage_stats_detail_records_since_marker():
    """历史累计无明细可拆 → 必须记 detail_since 起点，供 UI 标注「自 X 起」。"""
    u = UsageStats(None)
    assert u.snapshot()["detail_since"] == "", "未累加明细前不应有起点"
    u.add_tokens_detail(total=186, prompt=18, completion=40, cache=128)
    assert u.snapshot()["detail_since"], "累加明细后必须记起点"


def test_usage_stats_detail_cross_day_keeps_total(tmp_path):
    p = tmp_path / "usage.json"
    p.write_text(json.dumps({
        "day": "2020-01-01", "today_req": 1, "today_tokens": 186,
        "total_req": 1, "total_tokens": 186,
        "today_prompt_tokens": 18, "today_completion_tokens": 40, "today_cache_tokens": 128,
        "total_prompt_tokens": 18, "total_completion_tokens": 40, "total_cache_tokens": 128,
        "since": "2020-01-01T00:00:00", "detail_since": "2020-01-01T00:00:00"}), encoding="utf-8")
    u = UsageStats(p)
    u.add_req()  # 触发跨天滚动
    s = u.snapshot()
    assert s["today_prompt_tokens"] == 0 and s["today_cache_tokens"] == 0  # 今日清
    assert s["total_prompt_tokens"] == 18 and s["total_cache_tokens"] == 128  # 累计不动


def test_usage_stats_detail_restores_from_disk(tmp_path):
    p = tmp_path / "usage.json"
    u = UsageStats(p)
    u.add_tokens_detail(total=186, prompt=18, completion=40, cache=128)
    u.snapshot()
    v = UsageStats(p)
    s = v.snapshot()
    assert s["total_prompt_tokens"] == 18 and s["total_cache_tokens"] == 128
    assert s["detail_since"]


def test_usage_stats_add_tokens_still_works_without_detail():
    """向后兼容：旧 add_tokens(总量) 路径不得因新增明细而失效。"""
    u = UsageStats(None)
    u.add_tokens(500)
    s = u.snapshot()
    assert s["total_tokens"] == 500
    assert s["total_prompt_tokens"] == 0  # 无明细观测 → 不编造拆分


# ---------- 4. _observe 接线 ----------

def test_observe_passes_detail_to_ledger():
    """_observe 必须把拆分后的明细送进账本，而不是只送总量。"""
    usage = FakeUsage()
    outcome = prod_dispatch.DispatchOutcome(
        200, {"Content-Type": ["text/event-stream"]}, SSE_TRAE_USAGE, "trae", "deepseek-v4-flash")
    chat_core._observe(None, usage, "deepseek-v4-flash", True, __import__("time").monotonic(),
                       200, outcome)
    assert usage.calls == [{"total": 186, "prompt": 18, "completion": 40, "cache": 128}]


def test_observe_falls_back_for_legacy_ledger():
    """旧账本只有 add_tokens：_observe 必须回退，不得因缺方法抛异常。"""
    usage = LegacyFakeUsage()
    outcome = prod_dispatch.DispatchOutcome(
        200, {"Content-Type": ["text/event-stream"]}, SSE_TRAE_USAGE, "trae", "deepseek-v4-flash")
    chat_core._observe(None, usage, "deepseek-v4-flash", True, __import__("time").monotonic(),
                       200, outcome)
    assert usage.tokens == [186]
