"""L5 环4 测试（Go metrics_prom.go 平移）：/metrics 载荷 = Prometheus 0.0.4 文本。

畏惧缺陷（变异定向）：
- 同家族重复写 HELP/TYPE（解析器报错）→ 恰好一次；
- 输出不确定（模型/账号序漂移）→ 两次抓取逐字节相等、模型字典序、realm cn→global→all、账号按 uid；
- 标签/HELP 未转义（模型名来自客户端）→ 反斜杠/引号/换行转义；
- 数值格式漂移（NaN/Inf/整数小数点）→ 逐例锁死；
- 无数据源家族造 0（waf/任务台账/凭证 mtime）→ 诚实缺省不输出。
"""
import math
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api.metrics_prom import (  # noqa: E402
    _escape_help, _escape_label, _format_value, _unix_of, write_prom_metrics,
)


def _model(name, **kw):
    base = {"model": name, "success": 0, "failed": 0, "streaming": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0,
            "cache_miss_tokens": 0, "cache_write_tokens": 0, "credit": 0.0,
            "avg_ttfb_ms": 0.0, "avg_latency_ms": 0.0, "tokens_per_sec": 0.0}
    base.update(kw)
    return base


# ---------------------------------------------------------------- 纯函数 ----------------------------------------------------------------
def test_format_value_int_float_nan_inf():
    assert _format_value(3.0) == "3"
    assert _format_value(-1.0) == "-1"
    assert _format_value(1.5) == "1.5"
    assert _format_value(float("nan")) == "NaN"
    assert _format_value(float("inf")) == "+Inf"
    assert _format_value(float("-inf")) == "-Inf"


def test_escape_label_backslash_quote_newline():
    assert _escape_label('a"b') == 'a\\"b'
    assert _escape_label("a\\b") == "a\\\\b"
    assert _escape_label("a\nb") == "a\\nb"


def test_escape_help_backslash_newline():
    assert _escape_help("a\\b") == "a\\\\b"
    assert _escape_help("a\nb") == "a\\nb"


def test_unix_of_string_number_none():
    assert _unix_of("1970-01-01T00:00:00+00:00") == 0.0
    assert _unix_of(123.0) == 123.0
    assert _unix_of(None) == 0.0
    assert _unix_of("not-a-time") == 0.0


# ---------------------------------------------------------------- 家族有无（诚实缺省） ----------------------------------------------------------------
def test_no_source_families_never_output():
    text = write_prom_metrics({"total": {}, "models": []})
    assert "wb2api_task_" not in text            # 任务台账未接线
    assert "waf" not in text                     # waf 无状态
    assert "credential_last_refresh" not in text  # 凭证文件 mtime 无台账


def test_pool_families_only_when_realms_present():
    assert "wb2api_pool_accounts_total" not in write_prom_metrics({"total": {}, "models": []})
    realms = [("cn", {"total": 2, "healthy": 1, "in_flight": 1}),
              ("global", {"total": 1, "healthy": 1, "in_flight": 0}),
              ("all", {"total": 3, "healthy": 2, "in_flight": 1})]
    text = write_prom_metrics({"total": {}, "models": []}, realms=realms)
    assert "wb2api_pool_accounts_total" in text
    assert "wb2api_pool_accounts{" in text        # 八态分解
    assert "wb2api_pool_in_flight" in text


def test_cred_families_only_when_creds_present():
    assert "wb2api_account_token_expires_seconds" not in write_prom_metrics({"total": {}, "models": []})
    creds = [{"account": "uid-abc", "realm": "cn", "expires_at_unix": 100.0,
              "fail_streak": 2, "needs_relogin": True}]
    text = write_prom_metrics({"total": {}, "models": []}, creds=creds)
    assert "wb2api_account_token_expires_seconds" in text
    assert "wb2api_account_refresh_fail_streak" in text
    assert "wb2api_account_needs_relogin" in text


# ---------------------------------------------------------------- HELP/TYPE 恰好一次 ----------------------------------------------------------------
def test_help_type_written_once_per_family():
    snap = {"total": {"success": 2, "failed": 0},
            "models": [_model("a", success=1), _model("b", success=1)]}
    text = write_prom_metrics(snap)
    assert text.count("# HELP wb2api_model_requests_total ") == 1
    assert text.count("# TYPE wb2api_model_requests_total counter") == 1
    assert text.count("# HELP wb2api_requests_total ") == 1


# ---------------------------------------------------------------- 确定性输出 ----------------------------------------------------------------
def test_deterministic_output_byte_identical():
    snap = {"since": "2026-11-29T14:55:17+08:00", "total": {"success": 1, "failed": 1},
            "models": [_model("b", success=1), _model("a", failed=1)]}
    realms = [("cn", {"total": 1, "healthy": 1, "in_flight": 0}),
              ("all", {"total": 1, "healthy": 1, "in_flight": 0})]
    creds = [{"account": "u1", "realm": "cn", "expires_at_unix": 5.0,
              "fail_streak": 0, "needs_relogin": False}]
    a = write_prom_metrics(snap, realms=realms, sticky_sessions=2,
                           cost_explore_events=7, creds=creds)
    b = write_prom_metrics(snap, realms=realms, sticky_sessions=2,
                           cost_explore_events=7, creds=creds)
    assert a == b


def test_models_emitted_in_lexicographic_order():
    snap = {"total": {}, "models": [_model("b", success=1), _model("a", success=1)]}
    text = write_prom_metrics(snap)
    ia = text.index('wb2api_model_requests_total{model="a"')
    ib = text.index('wb2api_model_requests_total{model="b"')
    assert ia < ib  # 输入 [b,a] → 输出字典序 [a,b]


def test_realms_emitted_in_given_order_cn_global_all():
    realms = [("cn", {"total": 1}), ("global", {"total": 1}), ("all", {"total": 1})]
    text = write_prom_metrics({"total": {}, "models": []}, realms=realms)
    icn = text.index('wb2api_pool_accounts_total{realm="cn"')
    iall = text.index('wb2api_pool_accounts_total{realm="all"')
    iglob = text.index('wb2api_pool_accounts_total{realm="global"')
    assert icn < iglob < iall  # cn → global → all


# ---------------------------------------------------------------- 转义 + 数值 + 标签形状 ----------------------------------------------------------------
def test_model_label_escaped_in_output():
    snap = {"total": {}, "models": [_model('we"ird\\x', success=1)]}
    text = write_prom_metrics(snap)
    assert 'model="we\\"ird\\\\x"' in text  # 引号与反斜杠均转义


def test_value_formats_in_output():
    snap = {"total": {"success": 3, "failed": 0},
            "models": [_model("a", avg_ttfb_ms=1500.0)]}  # /1000 → 1.5
    text = write_prom_metrics(snap)
    assert 'wb2api_requests_total{status="success"} 3' in text   # 整数无小数点
    assert 'wb2api_model_avg_ttfb_seconds{model="a"} 1.5' in text  # 浮点


def test_nan_inf_propagated_to_output():
    snap = {"total": {}, "models": [
        _model("nan", avg_ttfb_ms=float("nan")),
        _model("inf", avg_latency_ms=float("inf"))]}
    text = write_prom_metrics(snap)
    assert 'wb2api_model_avg_ttfb_seconds{model="nan"} NaN' in text
    assert 'wb2api_model_avg_latency_seconds{model="inf"} +Inf' in text


def test_no_label_sample_has_no_braces():
    text = write_prom_metrics({"total": {}, "models": []}, sticky_sessions=4)
    assert "wb2api_sticky_sessions 4" in text        # 无标签 → 无花括号
    assert "wb2api_sticky_sessions{" not in text


def test_since_converted_to_unix_seconds():
    text = write_prom_metrics({"since": "1970-01-01T00:00:00+00:00", "total": {}, "models": []})
    assert "wb2api_stats_since_timestamp_seconds 0" in text
