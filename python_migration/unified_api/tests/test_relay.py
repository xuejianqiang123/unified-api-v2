"""阶段 3 S1 relay 单测：注入点 + golden 之外的语义（save/ticker/写序列）。

golden 对拍证明「Go 输出 == Python 输出」；本文件证明注入点（FakeClock/FakeFS/
FakeTransport）本身的可控性与受控调度语义，二者互补。
"""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone

import pytest

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import gojson, relay
from python_migration.unified_api.testkit import FakeFS

K1, K2 = "sk-1111111111111111", "sk-2222222222222222"


def mkpool(**kw):
    opts = relay.Options(seed=[{
        "name": "s1", "base_url": "https://s1.example.com/v1",
        "keys": [{"key": K1}, {"key": K2}],
    }], **kw)
    clock = kw.pop("clock", FakeClock())
    fs = kw.pop("fs", FakeFS(clock))
    return relay.Pool(opts, clock=clock, fs=fs), clock, fs


# ---- 纯函数 ----

def test_fingerprint_and_mask_utf8_bytes():
    assert relay.fingerprint(K1) == "c3fd5bde1456160b"
    assert relay.maskKey("sk-abcdefgh") == "sk-***efgh"
    assert relay.maskKey("短") == "\ufffd\ufffd***"  # Go 逐字节替换，非 Python 合并
    assert relay.maskKey("密钥abcdefgh中文") == "密***\ufffd文"
    assert relay.maskKey("  ") == ""


def test_round3_half_away_from_zero():
    assert relay.round3(0.999998) == 1.0
    assert relay.round3(0.9995) == 1.0
    assert relay.round3(-0.0005) == -0.001
    assert relay.round3(float("nan")) == 0.0


def test_quota_exhausted_tolerance():
    q = relay.FreeCallQuota(enabled=True, window_used=0.999998, window_limit=1,
                            weekly_used=1.0003, weekly_limit=5)
    assert q.window_exhausted() and not q.weekly_exhausted() and q.exhausted()
    q2 = relay.FreeCallQuota(enabled=True, window_used=0.998, window_limit=1)
    assert not q2.exhausted()
    q3 = relay.FreeCallQuota(enabled=False, window_used=99, window_limit=1)
    assert not q3.exhausted()


def test_quota_reset_at_injects_clock():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    q = relay.parse_free_call(
        gojson.dumps({"success": True, "data": {
            "enabled": True, "window_used": 0.1, "window_reset_in": 2546,
            "week_reset_in": 119477, "level": {"name": "白银", "window_limit": 1, "weekly_limit": 5},
        }}), now_fn=lambda: now)
    assert q.window_reset_at() == now + timedelta(seconds=2546)
    assert q.week_reset_at() == now + timedelta(seconds=119477)
    assert q.d["fetched_at"] == "2026-01-01T00:00:00Z"


def test_looks_like_quota_err_auth_blacklist_first():
    assert relay.looks_like_quota_err("余额不足")
    assert relay.looks_like_quota_err("insufficient_quota")
    for bad in ("401 unauthorized", "无效的令牌", "无效key", "invalid api key quota"):
        assert not relay.looks_like_quota_err(bad)


def test_chat_completions_url_variants():
    assert relay.chat_completions_url("https://h/v1") == "https://h/v1/chat/completions"
    assert relay.chat_completions_url("https://h") == "https://h/v1/chat/completions"
    assert relay.chat_completions_url("https://h/openai/v1") == "https://h/openai/v1/chat/completions"
    assert relay.chat_completions_url("https://h/v1/chat/completions?x=1") == "https://h/v1/chat/completions"
    with pytest.raises(relay.RelayError):
        relay.chat_completions_url("")


# ---- Pool 状态机（注入 now）----

def test_pick_two_tier_priority_and_sticky_cursor():
    opts = relay.Options(selection_mode="round_robin", seed=[{
        "name": "s1", "base_url": "https://s1.example.com/v1",
        "keys": [{"key": K1, "priority": 2}, {"key": K2, "priority": 1},
                 {"key": "sk-3333333333333333", "priority": 3}],
    }])
    p = relay.Pool(opts)
    want = relay.fingerprint(K2)
    assert all(p.pick()["fp"] == want for _ in range(8))
    p.toggle_key(want, True)
    assert all(p.pick()["fp"] == relay.fingerprint(K1) for _ in range(4))


def test_note_fail_cooldown_backoff_and_heal():
    p, clock, _ = mkpool()
    fp1 = relay.fingerprint(K1)
    p.note_fail(fp1, relay.FailRate, "429")
    assert p.status()[0]["keys"][0]["cool_kind"] == "rate"
    assert p.status()[0]["keys"][0]["cooling"] is True
    p.note_success(fp1)
    assert p.status()[0]["keys"][0]["cooling"] is False
    # 429 指数退避：第二次更长
    p.note_fail(fp1, relay.FailRate, "429")
    first = p.status()[0]["keys"][0]["cool_remaining_sec"]
    p.note_fail(fp1, relay.FailRate, "429")
    second = p.status()[0]["keys"][0]["cool_remaining_sec"]
    assert second > first


def test_heal_quota_cooldown_h01_h06_h07():
    clock = FakeClock()
    fs = FakeFS(clock)
    state = {"endpoints": [{
        "name": "s1", "base_url": "https://s1.example.com/v1",
        "keys": [{"fingerprint": relay.fingerprint(K1), "key": K1,
                  "cool_until": "2099-01-01T00:00:00Z", "cool_kind": "", "last_err": "余额不足"}],
    }]}
    p = relay.Pool(relay.Options(), clock=clock, fs=fs, state=state)
    p.set_quota_for_test("s1", relay.FreeCallQuota(enabled=True, window_used=0.2, window_limit=1))
    p.heal_quota_cooldown()
    assert p.pick() is not None

    for bad in ("无效的令牌", "401 unauthorized"):
        state["endpoints"][0]["keys"][0]["last_err"] = bad
        p2 = relay.Pool(relay.Options(), clock=FakeClock(), state=state)
        p2.set_quota_for_test("s1", relay.FreeCallQuota(enabled=True, window_used=0.2, window_limit=1))
        p2.heal_quota_cooldown()
        assert p2.pick() is None


def test_health_three_states():
    p, _, _ = mkpool()
    assert p.health() == (2, 2)
    fp1, fp2 = relay.fingerprint(K1), relay.fingerprint(K2)
    p.note_fail(fp1, relay.FailAuth, "bad")
    p.note_fail(fp2, relay.FailAuth, "bad")
    assert p.health() == (0, 2)
    p.toggle_key(fp1, False)
    assert p.health() == (1, 2)


def test_save_locked_uses_fake_fs_atomic_semantics():
    p, _, fs = mkpool()
    # 构造会落盘的状态文件
    from python_migration.oracle.clock import FakeClock as FC
    c = FC()
    f = FakeFS(c)
    opts = relay.Options(state_file="data/relay.json", seed=[{
        "name": "s1", "base_url": "https://s1.example.com/v1", "keys": [{"key": K1}],
    }])
    p2 = relay.Pool(opts, clock=c, fs=f)
    p2.save()
    ops = [x["op"] for x in f.calls]
    assert "makedirs" in ops and "write_bytes" in ops and "chmod" in ops and "rename" in ops
    wb = next(x for x in f.calls if x["op"] == "write_bytes")
    assert wb["args"]["mode"] == 0o600
    assert any(x["op"] == "rename" and x["args"].get("dst") == "data/relay.json" for x in f.calls)
    assert f.exists("data/relay.json")


def test_crud_operations():
    p, _, _ = mkpool()
    fp = p.add_key("s1", "sk-4444444444444444", "", 4)
    assert fp == relay.fingerprint("sk-4444444444444444")
    p.set_key_priority(fp, 0)
    p.toggle_key(fp, True)
    assert p.status()[0]["keys"][2]["disabled"] is True
    p.reorder("s1", [fp])
    assert p.status()[0]["keys"][0]["fingerprint"] == fp
    p.remove_key(fp)
    assert len(p.status()[0]["keys"]) == 2
    with pytest.raises(relay.RelayError):
        p.add_key("s1", "", "", 0)


# ---- B 岛：FakeTransport + 写序列 ----

def _json_body(choices=1):
    return gojson.dumps({"choices": [{"text": "ok"}] * choices})


def test_client_chat_json_success_writes_x_relay_key():
    p, _, _ = mkpool()
    t = relay.FakeTransport([relay.Response(200, _json_body(),
                                            {"Content-Type": ["application/json"]})])
    c = relay.Client(p, t)
    out = c.chat(b'{"model":"m","messages":[]}')
    assert out["status"] == 200
    assert out["headers"]["X-Relay-Key"] == [relay.fingerprint(K1)]
    assert out["write_calls"] == [f"W:{len(_json_body())}"]
    assert base64.b64decode(out["body_b64"]) == _json_body()


def test_client_chat_empty_completion_switches_key():
    p, _, _ = mkpool()
    t = relay.FakeTransport([
        relay.Response(200, gojson.dumps({"choices": []}), {"Content-Type": ["application/json"]}),
        relay.Response(200, _json_body(), {"Content-Type": ["application/json"]}),
    ])
    c = relay.Client(p, t)
    out = c.chat(b'{"model":"m"}')
    assert out["status"] == 200
    assert out["headers"]["X-Relay-Key"] == [relay.fingerprint(K2)]
    assert len(t.calls) == 2  # 换了一把 key 重放


def test_client_chat_4xx_non_retryable_no_key_penalty():
    p, _, _ = mkpool()
    t = relay.FakeTransport([relay.Response(400, b'{"error":{"message":"unknown model"}}')])
    c = relay.Client(p, t)
    out = c.chat(b'{"model":"bad"}')
    assert out["status"] == 400
    assert len(t.calls) == 1  # 不重试
    assert p.status()[0]["keys"][0]["consec_fails"] == 0


def test_client_chat_sse_chunks_flush():
    p, _, _ = mkpool()
    chunks = (b"data: a\n\n", b"data: b\n\n")
    t = relay.FakeTransport([relay.Response(200, b"data: a\n\ndata: b\n\n",
                                            {"Content-Type": ["text/event-stream"]}, chunks)])
    c = relay.Client(p, t)
    out = c.chat(b'{"model":"m","stream":true}')
    expected_calls: list[str] = []
    for x in chunks:
        expected_calls.extend([f"W:{len(x)}", "F"])
    assert out["write_calls"] == expected_calls


def test_quota_client_login_and_401_relogin():
    clock = FakeClock()
    t = relay.FakeTransport([
        relay.Response(401, b"token expired"),
        relay.Response(200, gojson.dumps({"data": {"access_token": "new-token"}})),
        relay.Response(200, gojson.dumps({"success": True, "data": {
            "enabled": True, "window_used": 0.1, "level": {"name": "L", "window_limit": 1},
        }})),
    ])
    qc = relay.QuotaClient("https://s1.example.com/v1", t, clock)
    qc.set_token("old-token")
    q, err = qc.fetch("user", "pass")
    assert err is None and q.d["enabled"] is True
    assert [c["url"] for c in t.calls] == [
        "https://s1.example.com/api/user/free-call",
        "https://s1.example.com/api/user/login",
        "https://s1.example.com/api/user/free-call",
    ]
    assert qc.token() == "new-token"
