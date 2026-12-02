"""阶段 3 S2 pool 单测：注入点 + golden 之外的语义。

golden 对拍证明「Go 输出 == Python 输出」；本文件证明注入点（FakeClock/FakeFS/
ScriptedRNG）本身的可控性、以及加权取整/inFlight CAS/watch 显式调度的语义。
"""
from __future__ import annotations

from dataclasses import dataclass

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import pool
from python_migration.unified_api.testkit import FakeFS


def mk(**kw):
    clock = kw.pop("clock", FakeClock())
    fs = kw.pop("fs", FakeFS(clock))
    return pool.Pool(clock=clock, fs=fs, **kw), clock, fs


# ---- priority order / selection mode ----

def test_set_priority_order_full_and_reject():
    p, _, _ = mk()
    for u in ("a", "b", "c"):
        p.add(u)
    assert p.set_priority_order(["c", "a", "b"]) == (True, ["c", "a", "b"])
    assert [p.by_uid[u].priority for u in ("a", "b", "c")] == [2, 3, 1]
    assert p.set_priority_order(["a", "b"]) == (False, None)       # 不全量
    assert p.set_priority_order(["a", "b", "b"]) == (False, None)  # 重复
    assert p.set_priority_order(["a", "b", "z"]) == (False, None)  # 未知
    assert p.set_priority_order(["a", "b", ""]) == (False, None)   # 空 uid


def test_priority_mode_only_highest_tier():
    p, _, _ = mk()
    for u in ("a", "b", "c"):
        p.add(u)
    p.set_priority_order(["c", "a", "b"])
    p.set_selection_mode("priority")
    assert p.selection_mode() == "priority"
    assert [p.pick() for _ in range(3)] == ["c", "c", "c"]


# ---- 加权取整 half-away-from-zero（非 round）----

def test_weighted_int_half_up_not_round():
    @dataclass
    class C:
        uid: str

    a, b = C("a"), C("b")
    # w*1e6 = 2.5 / 1.5：int(x+0.5) -> 3 / 2；Python round() -> 2 / 2。
    # 注入 r=2：half-up 落在 a（区间 [0,3)），round 会落在 b（区间 [2,4)）。
    p, _, _ = mk()
    p.rng = pool.ScriptedRNG([2])
    got = p._pick_weighted([{"e": a, "w": 0.0000025}, {"e": b, "w": 0.0000015}])
    assert got is a
    assert p.rng.calls == [{"method": "int64", "n": 5, "result": 2}]


def test_scripted_rng_calls_recorded():
    p, _, _ = mk()
    p.rng = pool.ScriptedRNG([0, 7, 999])
    assert p.rng.int64(2) == 0
    assert p.rng.int64(10) == 7
    assert p.rng.int64(3) == 0          # 序列用尽后回 0
    assert [c["method"] for c in p.rand_calls] == ["int64"] * 3
    assert [c["result"] for c in p.rand_calls] == [0, 7, 0]
    p.rng.reset()
    assert p.rand_calls == []


# ---- inFlight CAS ----

def test_inflight_cas_limit_and_release_idempotent():
    p, _, _ = mk()
    p.add("u1")
    p.set_max_in_flight(2)
    assert p.acquire("u1") is True
    assert p.acquire("u1") is True
    assert p.acquire("u1") is False
    assert p.status("u1")["in_flight"] == 2
    p.release("u1")
    p.release("u1")
    assert p.status("u1")["in_flight"] == 0
    p.release("u1")                     # 幂等：不会减成负数
    assert p.status("u1")["in_flight"] == 0
    assert p.acquire("u1") is True      # 0 -> 1
    assert p.acquire("u1") is True      # 1 -> 2
    assert p.acquire("u1") is False     # 满额
    assert p.acquire("missing") is False


# ---- 状态机五维正交 ----

def test_disable_clears_cooling_but_keeps_breaker():
    from datetime import timedelta

    p, clock, _ = mk()
    p.add("u1")
    p.cooldown_soft_rate("u1", 3600.0, None, "429 rate limit")
    # 带 resetAt 才写 modelCooldowns（Go CooldownSoftForModel 无 resetAt 时清空）。
    p.cooldown_soft_for_model("u1", 3600.0, clock.now() + timedelta(seconds=3600), "m1", "6004")
    p.set_breaker(1, 3600.0, 7200.0)
    p.note_error("u1")
    before = p.status("u1")
    assert before["cooling"] is True and before["soft_streak"] >= 1
    # G18：RateLimitedModel 行含 until/reset_at（Go 非指针 time.Time + omitempty
    # quirk 恒出，state.go:731-747；reset_at 虽仅非零赋值但序列化照写零时刻）。
    assert before["rate_limited_models"] == [
        {"model": "m1", "until": "2026-01-01T01:00:00Z",
         "reset_at": "2026-01-01T01:00:00Z", "reason": "6004"}
    ]

    p.disable("u1", "account banned")
    after = p.status("u1")
    assert after["disabled"] is True
    assert after["disabled_reason"] == "account banned"
    assert after["soft_streak"] == 0                    # cooling 域被清
    assert after["rate_limited_models"] == []           # 冷却域被清
    assert after["cooling"] is True                     # breaker 域保留
    assert after["breaker_fails"] == before["breaker_fails"]


def test_fakeclock_cooldown_expiry_restores():
    p, clock, _ = mk()
    p.add("u1")
    p.set_credits("u1", 100)
    p.cooldown("u1", pool.COOL_SOFT, 2.0, "429")
    assert p.status("u1")["cooling"] is True
    clock.advance(3.0)
    assert p.status("u1")["cooling"] is False
    assert p.available_uids() == ["u1"]


def test_session_dead_three_strikes_then_revive():
    p, _, _ = mk()
    p.add("u1")
    assert p.note_session_dead("u1") is False
    assert p.note_session_dead("u1") is False
    assert p.note_session_dead("u1") is True
    st = p.status("u1")
    assert st["disabled"] is True and st["needs_relogin"] is True
    assert p.revive_disabled("u1") is True
    assert p.status("u1")["disabled"] is False


# ---- realm / groups 过滤 ----

def test_realm_and_groups_filter():
    p, _, _ = mk()
    p.add("cn1", realm="cn")
    p.add("gl1", realm="global")
    p.add("tagged", realm="global", groups=["internal"])
    p.add("plain", realm="global")
    assert p.available_uids(realm="cn") == ["cn1"]
    assert sorted(p.available_uids(realm="global")) == ["gl1", "plain", "tagged"]
    assert p.available_uids(groups=["internal"]) == ["tagged"]


def test_min_pick_gap_is_instance_attribute():
    p1, _, _ = mk(min_pick_gap=0.0)
    p2, _, _ = mk(min_pick_gap=5.0)
    assert p1.min_pick_gap == 0.0
    assert p2.min_pick_gap == 5.0


# ---- watch 显式调度 / 持久化 ----

def test_watch_tick_only_reloads_on_fingerprint_change():
    clock = FakeClock()
    fs = FakeFS(clock)
    fs.makedirs("auths", 0o755)
    fs.write_bytes("auths/u1.json", b"{}", 0o644)
    p = pool.Pool(clock=clock, fs=fs)
    p.start_watch("auths")
    assert p.watch_tick(lambda d: [{"uid": "u1"}]) is False  # 指纹未变
    assert p.by_uid == {}

    fs.write_bytes("auths/u2.json", b"{}", 0o644)
    assert p.watch_tick(lambda d: [{"uid": "u1"}, {"uid": "u2"}]) is True
    assert sorted(p.by_uid) == ["u1", "u2"]


def test_save_load_fakefs_roundtrip():
    clock = FakeClock()
    fs = FakeFS(clock)
    p = pool.Pool("state/pool.json", clock=clock, fs=fs)
    p.add("u1")
    p.set_credits("u1", 50)
    p.cooldown("u1", pool.COOL_SOFT, 3600.0, "429")
    p.save(forced=True)
    assert fs.exists("state/pool.json")

    q = pool.Pool("state/pool.json", clock=clock, fs=fs)
    st = q.status("u1")
    assert st["credits"] == 50
    assert st["cooling"] is True
    assert st["cool_kind"] == "soft_rate"
