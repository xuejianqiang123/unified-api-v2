"""G18 /status 公共键兼容层：Go 键面（handler_status.go:35-91 + entry.go 逐键）。

钉死四件事：
1. Go 全键 + Python 既有键**并存**（形状替换非单向删减）；task_ledger 未接线**不写键**。
2. accounts[] 行形 time quirk（entry.go:97-100 自证）：非指针 time.Time + omitempty
   **不省略**，零值恒出 "0001-01-01T00:00:00Z"；指针（cred_written_at/refresh_ok_at）
   才真省略；嵌套 rate_limited_models/model_costs 行同 quirk（CostPer1k/LastSeen
   无 omitempty 恒出，Samples omitempty 省 0）。
3. 空池诚实零值（account_pool=None → accounts:[] 计数全 0，不伪造）。
4. 真池取数：counts/realm_totals 五键 / cost_explore 键内 \\x1f→"|" / providers 块
   （workbuddy 恒出、doubao 恒出无健康数、trae 门=接线、relay 门=号池注入）。
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

import pytest  # noqa: E402

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import (  # noqa: E402
    pool as pool_mod, prod_config, prod_gateway, relay, shadow_auth, status_view,
)
from python_migration.unified_api.testkit import FakeFS  # noqa: E402

ZERO = "0001-01-01T00:00:00Z"  # Go time.Time 零值字面量
TEST_KEY = "sk-prod-selftest-4c1d9e2a7b"


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch):
    monkeypatch.setattr(shadow_auth, "load_api_key", lambda: TEST_KEY)


def _cfg(aliases=None, extra_providers=None):
    providers = {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"}}
    providers.update(extra_providers or {})
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": TEST_KEY,
        "aliases": aliases if aliases is not None else {"m": {"providers": ["trae"], "model": "m"}},
        "providers": providers,
        "pool": {"selection_mode": "priority"}, "session_sticky": {"enabled": False},
    }).encode()
    return prod_config.load_prod_config(raw)


class _RO:
    def exists(self, path): return False
    def read_bytes(self, path): return b"{}"


# ---- 时间单实现 + cstDay ----

def test_go_time_single_impl_and_zero_literal():
    # 单实现防漂移（本项目曾出现双实现教训）：status_view 复用 relay._go_time。
    assert status_view.go_time is relay._go_time
    assert status_view.GO_ZERO_TIME == ZERO


def test_cst_day_plus8_boundary():
    cst_day = status_view.cst_day
    assert cst_day(datetime(2026, 1, 1, 15, 59, 59, tzinfo=timezone.utc)) == "2026-01-01"
    assert cst_day(datetime(2026, 1, 1, 16, 0, 0, tzinfo=timezone.utc)) == "2026-01-02"
    assert cst_day(datetime(2026, 7, 1, 0, 0, 0)) == "2026-07-01"  # 无 tz 按 UTC


# ---- accounts[] 行形（entry.go 字段序投影） ----

def test_go_account_row_minimal_quirk_shape():
    # 精确相等：time quirk 5 键恒出零值；bool 与 0 计数恒出；其余 omitempty 全省。
    assert status_view.go_account_row({}) == {
        "uid": "", "credits": 0, "cooling": False,
        "until": ZERO,                      # quirk 恒出
        "disabled": False, "manual_disabled": False,
        "last_success": ZERO,               # quirk 恒出
        "last_err": ZERO,                   # quirk 恒出
        "consecutive_fails": 0,
        "degrade_until": ZERO,              # quirk 恒出
        "in_flight": 0, "breaker_fails": 0,
        "breaker_until": ZERO,              # quirk 恒出
        "token_expired": False,
        "refresh_fail_streak": 0, "session_dead_fails": 0, "needs_relogin": False,
    }


def test_go_account_row_full_shape_nested_and_pointer():
    row = {
        "uid": "u1", "realm": "cn", "groups": ["g1"], "nickname": "n1", "priority": 3,
        "credits": 12, "cooling": True, "cool_kind": "soft", "cool_remaining_sec": 8.5,
        "until": "2026-01-01T01:00:00Z", "reason": "429", "soft_streak": 2,
        "rate_limited_models": [{"model": "m1", "until": "2026-01-01T01:00:00Z",
                                 "reset_at": "2026-01-01T01:00:00Z", "reason": "6004"}],
        "model_costs": [{"model": "m1", "cost_per_1k": 2.0,
                         "last_seen": "2026-01-01T00:30:00Z", "samples": 1}],
        "disabled": True, "disabled_reason": "banned", "manual_disabled": True,
        "manual_reason": "hold", "success_count": 9, "err_total": 4,
        "last_success": "2026-01-01T00:10:00Z", "last_err": "2026-01-01T00:20:00Z",
        "consecutive_fails": 1, "degrade_until": "2026-01-01T02:00:00Z", "in_flight": 2,
        "breaker_fails": 3, "breaker_until": "2026-01-01T03:00:00Z",
        "token_expires_at": 1767225600, "token_expired": True,
        "cred_written_at": "2026-01-01T00:05:00Z",  # 指针且迁移库无台账 → 不许出键
        "refresh_ok_at": "2026-01-01T00:06:00Z",    # 指针非零 → 出键
        "refresh_fail_streak": 5, "session_dead_fails": 2, "needs_relogin": True,
        "last_refresh_err": "oauth expired",
    }
    out = status_view.go_account_row(row)
    assert out == {
        "uid": "u1", "realm": "cn", "groups": ["g1"], "nickname": "n1", "priority": 3,
        "credits": 12, "cooling": True, "cool_kind": "soft", "cool_remaining_sec": 8.5,
        "until": "2026-01-01T01:00:00Z", "reason": "429", "soft_streak": 2,
        "rate_limited_models": [{"model": "m1", "until": "2026-01-01T01:00:00Z",
                                 "reset_at": "2026-01-01T01:00:00Z", "reason": "6004"}],
        "model_costs": [{"model": "m1", "cost_per_1k": 2.0,
                         "last_seen": "2026-01-01T00:30:00Z", "samples": 1}],
        "disabled": True, "disabled_reason": "banned", "manual_disabled": True,
        "manual_reason": "hold", "success_count": 9, "err_total": 4,
        "last_success": "2026-01-01T00:10:00Z", "last_err": "2026-01-01T00:20:00Z",
        "consecutive_fails": 1, "degrade_until": "2026-01-01T02:00:00Z", "in_flight": 2,
        "breaker_fails": 3, "breaker_until": "2026-01-01T03:00:00Z",
        "token_expires_at": 1767225600, "token_expired": True,
        "refresh_ok_at": "2026-01-01T00:06:00Z",
        "refresh_fail_streak": 5, "session_dead_fails": 2, "needs_relogin": True,
        "last_refresh_err": "oauth expired",
    }
    assert "cred_written_at" not in out


def test_go_account_row_nested_rows_missing_times_quirk_zero():
    out = status_view.go_account_row({
        "uid": "x", "rate_limited_models": [{"model": "m"}],
        "model_costs": [{"model": "m", "cost_per_1k": 0.0}],
    })
    # 嵌套行时间 quirk：缺 until/reset_at/last_seen 照写零时刻；
    # CostPer1k/LastSeen 无 omitempty 恒出；Samples omitempty 省 0；Reason 空省。
    assert out["rate_limited_models"] == [{"model": "m", "until": ZERO, "reset_at": ZERO}]
    assert out["model_costs"] == [{"model": "m", "cost_per_1k": 0.0, "last_seen": ZERO}]


# ---- build_go_status：空池诚实零值 ----

def test_build_go_status_empty_pool_honest_zero():
    body = status_view.build_go_status(_cfg(), account_pool=None,
                                       relay_pool=None, trae_wired=False)
    # Go 全键；task_ledger 未接线不写键。
    for key in ("accounts", "total", "healthy", "cooling", "disabled", "in_flight_full",
                "realm_totals", "sticky_sessions", "redis_mode", "cost_explore",
                "daily_budget", "providers"):
        assert key in body
    assert "task_ledger" not in body
    assert body["accounts"] == []
    assert [body[k] for k in ("total", "healthy", "cooling", "disabled",
                              "in_flight_full")] == [0, 0, 0, 0, 0]
    five = {"total": 0, "healthy": 0, "cooling": 0, "disabled": 0, "in_flight_full": 0}
    assert body["realm_totals"] == {"cn": five, "global": five}
    assert body["sticky_sessions"] == 0
    assert body["redis_mode"] == "noop"
    assert body["cost_explore"] == {"events_total": 0, "per_model": {}}
    assert body["daily_budget"] == {"used": 0, "limit": 0, "rejected": 0,
                                    "day": re.fullmatch(r"\d{4}-\d{2}-\d{2}",
                                                       body["daily_budget"]["day"]).group()}
    # providers：workbuddy/doubao 恒出（别名归属 0 + 健康零值）；trae/relay 门不满足不出现。
    assert set(body["providers"]) == {"workbuddy", "doubao"}
    assert body["providers"]["workbuddy"] == {"aliases": 0, "aliases_public": 0,
                                              "aliases_own": 0, "healthy": 0, "total": 0}
    assert body["providers"]["doubao"] == {"aliases": 0, "aliases_public": 0,
                                           "aliases_own": 0}  # 无健康数（未知≠0）


# ---- build_go_status：真池取数 ----

def test_build_go_status_real_pool_counts_and_cost_explore():
    clock = FakeClock()  # 2026-01-01T00:00:00Z
    p = pool_mod.Pool(clock=clock, fs=FakeFS(clock))
    p.add("u1", "cn")
    p.add("u2", "global")
    p.add("u3", "cn")
    p.disable("u3", "banned")
    p.cooldown("u2", pool_mod.COOL_SOFT, 3600.0, "429")
    p.cooldown_soft_for_model("u2", 3600.0, clock.now() + timedelta(seconds=3600), "m1", "6004")
    p.note_model_cost("u1", "m1", 2.0, 1000)  # per1k = 2.0/1000*1000 = 2.0
    p.explore_last["cn\x1fm1"] = clock.now()
    p.cost_explore_events = 5

    body = status_view.build_go_status(_cfg(), account_pool=p,
                                       relay_pool=None, trae_wired=False)
    assert body["total"] == 3 and body["healthy"] == 1
    assert body["cooling"] == 1 and body["disabled"] == 1 and body["in_flight_full"] == 0
    five = {"total": 0, "healthy": 0, "cooling": 0, "disabled": 0, "in_flight_full": 0}
    assert body["realm_totals"] == {
        "cn": {**five, "total": 2, "healthy": 1, "disabled": 1},
        "global": {**five, "total": 1, "cooling": 1},
    }
    # cost_explore：键内 \x1f → "|"（Go CostExploreStatus 同款）；值 RFC3339。
    assert body["cost_explore"] == {"events_total": 5,
                                    "per_model": {"cn|m1": "2026-01-01T00:00:00Z"}}
    rows = {r["uid"]: r for r in body["accounts"]}
    assert set(rows) == {"u1", "u2", "u3"}  # list_status 按 uid 排序
    assert rows["u1"]["model_costs"] == [
        {"model": "m1", "cost_per_1k": 2.0, "last_seen": "2026-01-01T00:00:00Z", "samples": 1}]
    assert rows["u2"]["rate_limited_models"] == [
        {"model": "m1", "until": "2026-01-01T01:00:00Z",
         "reset_at": "2026-01-01T01:00:00Z", "reason": "6004"}]
    assert rows["u3"]["disabled"] is True and rows["u3"]["disabled_reason"] == "banned"
    assert rows["u1"]["realm"] == "cn" and rows["u2"]["realm"] == "global"


# ---- providers 块（Go providerStatus） ----

def test_provider_status_alias_attribution_and_gates():
    cfg = _cfg({
        "a1": {"providers": ["trae"], "model": "a1"},            # 独占 → own
        "a2": {"providers": ["trae", "relay"], "model": "a2"},   # 多候选 → public
        "a3": {"provider": "doubao", "model": "a3"},             # 兜底 provider → own doubao
    }, extra_providers={"relay": {"enabled": True}})  # relay.enabled = 分发开关（与号池健康独立）
    p = pool_mod.Pool(clock=FakeClock(), fs=FakeFS(FakeClock()))
    p.add("w1")
    rp = relay.Pool(relay.Options(seed=[{"name": "s1", "base_url": "https://s1.example.com/v1",
                                         "keys": [{"key": "sk-1111111111111111"}]}]),
                    clock=FakeClock(), fs=FakeFS(FakeClock()))
    out = status_view.provider_status(cfg, account_pool=p, relay_pool=rp, trae_wired=True)
    assert set(out) == {"workbuddy", "doubao", "trae", "relay"}
    assert out["trae"] == {"aliases": 2, "aliases_public": 1, "aliases_own": 1}
    assert out["doubao"] == {"aliases": 1, "aliases_public": 0, "aliases_own": 1}
    assert out["workbuddy"] == {"aliases": 0, "aliases_public": 0, "aliases_own": 0,
                                "healthy": 1, "total": 1}  # 号池健康度
    assert out["relay"] == {"aliases": 1, "aliases_public": 1, "aliases_own": 0,
                            "enabled": True, "healthy": 1, "total": 1}


def test_provider_status_gates_and_empty_aliases():
    # 门：trae 仅接线出现、relay 仅号池注入出现；无别名 → 空表（调用方不写键）。
    out = status_view.provider_status(_cfg({"a1": {"providers": ["trae"]}}),
                                      trae_wired=False)
    assert set(out) == {"workbuddy", "doubao"}
    body = status_view.build_go_status(_cfg({}), account_pool=None,
                                       relay_pool=None, trae_wired=False)
    assert "providers" not in body  # 无别名 → 不写键


# ---- 网关级：公共键兼容层（Go 键 + Python 既有键并存） ----

def test_gateway_status_compat_layer_coexists():
    cfg = _cfg()
    clock = FakeClock()
    accounts = pool_mod.Pool("data/state.json", clock=clock, fs=_RO())
    transport = relay.FakeTransport()
    client = relay.Client(relay.Pool(relay.Options(state_file=""), clock=clock, fs=_RO(),
                                     state={"endpoints": []}), transport=transport)
    app = prod_gateway.build_prod_app(cfg, client, _RO(), trae_transport=transport,
                                      account_pool=accounts)
    body = TestClient(app, headers={"Authorization": "Bearer " + TEST_KEY}).get("/status").json()
    for key in ("accounts", "total", "realm_totals", "sticky_sessions", "redis_mode",
                "cost_explore", "daily_budget", "providers"):  # Go 键面
        assert key in body
    for key in ("ok", "mode", "config", "relay", "relay_writer_owner", "writer",
                "tool_capable_check", "s4_modules"):  # Python 既有键（并存，非删减）
        assert key in body
    assert body["ok"] is True and body["mode"] == "prod"
    assert "task_ledger" not in body
    assert body["accounts"] == []  # 空账号池诚实零值
