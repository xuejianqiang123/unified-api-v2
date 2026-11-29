"""阶段 3 S3 upstream 单测：5 全局 mu reset、4 类 goroutine 受控调度、
纯函数边界（golden 之外）。三段协议壳的 B6 由 test_upstream_refresh.py 单独覆盖。
"""
from __future__ import annotations

import base64

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import auth, upstream, upstream_refresh


# ---- 5 处全局 mu → 实例属性 + reset ----

def test_five_caches_reset_isolated_per_client():
    a, b = upstream.Client(), upstream.Client()
    a.global_models.set([{"id": "m1"}], "fp-1")
    a.model_catalog.catalog["m1"] = {"ctx": 1}
    a.modelsdev.entries["m1"] = {"ctx": 1}
    a.memo.responses["k"] = "v"
    a.device_token.tokens["u1"] = "t1"
    a.scheduler.runs.append("client_refresh")

    # 另一实例不受影响（实例属性，非包级全局）
    assert b.global_models.models == []
    assert b.model_catalog.catalog == {}
    assert b.modelsdev.entries == {}
    assert b.memo.responses == {}
    assert b.device_token.tokens == {}

    a.reset_all()
    assert a.global_models.models == [] and a.global_models.fingerprint == ""
    assert a.model_catalog.catalog == {} and a.model_catalog.loaded is False
    assert a.modelsdev.entries == {} and a.modelsdev.etag == ""
    assert a.memo.responses == {} and a.memo.device_token == ""
    assert a.device_token.tokens == {}
    assert a.scheduler.runs == []


def test_cache_reset_releases_inflight_guard():
    c = upstream.GlobalModelsCache()
    c.inflight = True
    c.reset()
    assert c.inflight is False


# ---- 4 类 goroutine 受控调度 ----

def test_four_goroutines_via_explicit_tick():
    clock = FakeClock()
    sched = upstream.TaskScheduler(clock)
    calls: list[str] = []
    for name in upstream.GOROUTINE_TASKS:
        sched.register(name, lambda n=name: calls.append(n), 1.0)

    assert sched.pending() == []          # 未推进时钟：无到期任务
    assert sched.tick() == []
    assert calls == []

    clock.advance(1.0)
    assert sched.pending() == sorted(upstream.GOROUTINE_TASKS)
    assert sched.tick() == sorted(upstream.GOROUTINE_TASKS)
    assert sorted(calls) == sorted(upstream.GOROUTINE_TASKS)
    assert sched.tick() == []             # 幂等：同一时刻不重复跑

    clock.advance(0.5)
    assert sched.tick() == []             # 未到 interval
    clock.advance(0.5)
    assert len(sched.tick()) == 4         # 累计 2.0s，再跑一轮
    assert len(calls) == 8


def test_scheduler_cancel_and_unknown_task():
    clock = FakeClock()
    sched = upstream.TaskScheduler(clock)
    try:
        sched.register("not_a_task", lambda: None, 1.0)
    except ValueError:
        pass
    else:
        raise AssertionError("未知任务应拒绝注册")

    sched.register("idle_monitor", lambda: None, 1.0)
    sched.cancel("idle_monitor")
    clock.advance(5.0)
    assert sched.tick() == []


# ---- 纯函数边界（golden 之外）----

def test_classify_precedence_examples():
    assert upstream.classify(429, '{"code":14018}') == upstream.ErrKind.HARD_CREDIT
    assert upstream.classify(429, '{"code":11140,"msg":"request illegal"}') == upstream.ErrKind.ACCOUNT_FAULT
    assert upstream.classify(401, "Offline user session not found and rate limit") == upstream.ErrKind.SESSION_DEAD
    assert upstream.classify(200, '{"msg":"quota exceeded"}') == upstream.ErrKind.HARD_CREDIT
    assert upstream.classify(400, '{"msg":"blocked by security policy"}') == upstream.ErrKind.CONTENT_BLOCKED
    assert upstream.classify(400, '{"code":11102}') == upstream.ErrKind.MODEL_BLOCKED
    assert upstream.classify(403, "<html>blocked</html>") == upstream.ErrKind.WAF_BLOCK


def test_gateway_hint_11135_and_unknown():
    assert upstream.gateway_hint(upstream.ErrKind.NONE, '{"code":11135}') == (
        "image data rejected by upstream; use a real/valid image, may need a new conversation")
    assert upstream.gateway_hint(upstream.ErrKind.CLIENT, "whatever") == ""
    assert upstream.gateway_hint(upstream.ErrKind.SOFT_RATE, "429") == "rate limited by upstream; retry after reset"


def test_parse_retry_after_units_and_bounds():
    assert upstream.parse_retry_after({"Retry-After": "3"}) == (3.0, True)
    assert upstream.parse_retry_after({"Retry-After-Ms": "250"}) == (0.25, True)
    assert upstream.parse_retry_after({"Retry-After": "not-a-number"}) == (0.0, False)
    assert upstream.parse_retry_after({"Retry-After": "0"}) == (0.0, False)
    assert upstream.parse_retry_after({"Retry-After": "999999"}) == (0.0, False)  # > 2h 丢弃


def test_cache_key_non_ascii_uid_is_utf8_stable():
    body = b'{"model":"m","messages":[]}'
    a = upstream.inject_prompt_cache_key(body, "账号ABC", "会话1")
    b = upstream.inject_prompt_cache_key(body, "账号ABC", "会话1")
    c = upstream.inject_prompt_cache_key(body, "账号ABD", "会话1")
    assert a == b and a != c
    import json as _json
    key = _json.loads(a)["prompt_cache_key"]
    assert key.startswith("wb2a-") and _json.loads(c)["prompt_cache_key"].startswith("wb2a-")
    # 坏 body 原样返回
    assert upstream.inject_prompt_cache_key(b"not-json", "u", "c") == b"not-json"


def test_prepare_body_sanitize_and_effort_default():
    src = b'{"model":"m1","stream":false,"reasoning_effort":"max","messages":[{"role":"user","content":"hi"}]}'
    out = upstream.prepare_body(src, sanitize=False,
                                efforts={"m1": ["low", "high"]}, defaults={"m1": "high"})
    obj = __import__("json").loads(out)
    assert obj["stream"] is True
    assert obj["stream_options"] == {"include_usage": True}
    assert obj["reasoning_effort"] == "high"  # 不支持 max → 降级到最高支持档
    assert upstream.prepare_body(b"", False) == b""


def test_aggregate_empty_stream():
    try:
        upstream.aggregate("data: [DONE]\n\n")
    except upstream.EmptyStreamError:
        pass
    else:
        raise AssertionError("[DONE] 单独一帧应判空流")
    out = upstream.aggregate(
        'data: {"id":"x","created":1,"model":"m","choices":[{"index":0,"delta":{"content":"a"},"finish_reason":null}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{"content":"b"},"finish_reason":"stop"}],"usage":{"total_tokens":4}}\n\n'
        'data: [DONE]\n\n')
    assert out["choices"][0]["message"]["content"] == "ab"
    assert out["choices"][0]["finish_reason"] == "stop"
    assert out["usage"] == {"total_tokens": 4}
    assert "id" not in out and "created" not in out


def test_fixed_tz_and_growth_date_boundary():
    assert upstream.soft_rate_reset_loc() == "UTC+8"
    assert upstream.growth_yesterday_date("2026-11-29T00:30:00+08:00") == "2026-11-28"
    assert upstream.growth_yesterday_date("2026-11-29T00:30:00Z") == "2026-11-28"  # UTC 00:30 → CST 08:30 仍是 29 日


def test_client_delegates_three_leg_refresh():
    """B6 壳复用：Client.refresh_token 委托 upstream_refresh，不重复实现。"""
    a = auth.Auth(access_token="old-at", refresh_token="old-rt", expires_at=100, domain="example.cn")
    body = '{"code":0,"data":{"accessToken":"new-at","refreshToken":"new-rt","expiresAt":1753603600}}'
    tr = upstream_refresh.FakeTransport(200, body)
    c = upstream.Client()
    c.refresh_token(a, tr, now_fn=lambda: 1753600000.0)
    assert a.access_token == "new-at"
    assert a.refresh_token == "new-rt"
    assert len(tr.calls) == 1
