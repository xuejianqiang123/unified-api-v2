"""生产模式网关测试（任务 #6 + 修复 #7）：真实上游序列由 FakeTransport 覆盖，无合成。

P0-1：多 provider 分发——alias.providers 顺序、model_by_provider 改写、relay 耗尽不挡其他家；
P0-2：空流/非 2xx 不得 WriteHeader(200)（SRV-S03）。
"""
import base64
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import (  # noqa: E402
    pool as pool_mod, prod_config, prod_dispatch, prod_gateway, prod_server,
    relay, shadow_auth,
)
from python_migration.unified_api.testkit import FakeFS, ReadOnlyOsFS  # noqa: E402

TEST_KEY = "sk-prod-selftest-4c1d9e2a7b"
UP_KEY = "sk-upstream-fake-01"
UP_KEY2 = "sk-upstream-fake-02"


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch):
    monkeypatch.setattr(shadow_auth, "load_api_key", lambda: TEST_KEY)


def _cfg(aliases=None, providers=None):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": TEST_KEY,
        "aliases": aliases or {"deepseek-v4-flash": {"providers": ["trae"]},
                               "glm-5.3": {"providers": ["trae"]}},
        "providers": providers or {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
                                   "relay": {"enabled": True, "state_file": "./data/relay.json",
                                             "selection_mode": "round_robin"}},
        # G12 验收双跑判据组合：pool=账号池语义、providers.relay=relay 选号、
        # session_sticky 不参与选号。修复前此组合启动即崩（pool 值串进 relay 枚举）。
        "pool": {"selection_mode": "priority"},
        "session_sticky": {"enabled": False},
    }).encode()
    return prod_config.load_prod_config(raw)


def _pool(state=None):
    st = state or {"endpoints": [{
        "name": "up", "base_url": "https://up.example.com/v1", "model_map": {},
        "keys": [{"fingerprint": relay.fingerprint(k), "key": k,
                  "cool_until": "", "consec_fails": 0} for k in (UP_KEY, UP_KEY2)],
    }]}
    return relay.Pool(relay.Options(state_file=""), clock=FakeClock(),
                      fs=ReadOnlyFsMem(), state=st)


class ReadOnlyFsMem:
    def exists(self, path): return False
    def read_bytes(self, path): return b"{}"


def _app(transport, cfg=None, pool=None, account_pool=None):
    cfg = cfg or _cfg()
    client = relay.Client(pool or _pool(), transport=transport)
    return prod_gateway.build_prod_app(cfg, client, ReadOnlyFsMem(), trae_transport=transport,
                                       account_pool=account_pool)


def _client(app):
    return TestClient(app, headers={"Authorization": "Bearer " + TEST_KEY})


def _msg(model="glm-5.3", stream=False):
    return {"model": model, "stream": stream,
            "messages": [{"role": "user", "content": "hi"}]}


SSE = (b'data: {"id":"c1","object":"chat.completion.chunk","model":"glm-5.3-real",'
       b'"choices":[{"index":0,"delta":{"content":"A"},"finish_reason":null}]}\n\n'
       b'data: {"id":"c1","object":"chat.completion.chunk","model":"glm-5.3-real",'
       b'"choices":[{"index":0,"delta":{"content":"B"},"finish_reason":"stop"}]}\n\n'
       b'data: [DONE]\n\n')

JSON_OK = b'{"id":"c1","object":"chat.completion","model":"glm-5.3-real","choices":[{"index":0,"message":{"role":"assistant","content":"REAL"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}}'


# ---------------------------------------------------------------- 基础 ----------------------------------------------------------------
def test_models_come_from_config_aliases_not_hardcoded():
    cfg = _cfg(aliases={"only-alias": {"providers": ["trae"]}})
    r = _client(_app(relay.FakeTransport(), cfg)).get("/v1/models")
    assert r.status_code == 200
    ids = [m["id"] for m in r.json()["data"]]
    assert ids == ["only-alias"] and "gpt-6-astra" not in ids and "hy3" not in ids


def test_withauth_three_states_and_healthz_public():
    app = _app(relay.FakeTransport())
    raw = TestClient(app)
    # 拍板②A 一次翻转（G2 healthz 恢复 Go 503 语义）：默认无 account_pool 注入 =
    # 空号池不可受理 → 503；「公开」判据=裸 client 也放行（非 401），与 /status 三态对照。
    assert raw.get("/healthz").status_code == 503
    assert raw.get("/status").status_code == 401
    assert TestClient(app, headers={"Authorization": "Bearer wrong"}).get("/status").status_code == 401
    assert raw.get("/v1/models").status_code == 401


# ---------------------------------------------------------------- G2 healthz 形状与条件（拍板②A） ----------------------------------------------------------------
def test_healthz_g2_503_shape_when_no_account_pool():
    r = TestClient(_app(relay.FakeTransport())).get("/healthz")
    assert r.status_code == 503
    assert r.headers["X-Service"] == "workbuddy2api"
    assert r.json() == {"healthy": 0, "total": 0, "service": "workbuddy2api",
                        "realm_servable": {"cn": False, "global": False}}


def test_healthz_g2_200_when_pool_servable():
    clock = FakeClock()
    p = pool_mod.Pool(clock=clock, fs=FakeFS(clock))
    p.add("u1", "cn")
    p.add("u2", "global")
    r = TestClient(_app(relay.FakeTransport(), account_pool=p)).get("/healthz")
    assert r.status_code == 200
    assert r.headers["X-Service"] == "workbuddy2api"
    d = r.json()
    assert d["healthy"] == 2 and d["total"] == 2 and d["service"] == "workbuddy2api"
    assert d["realm_servable"] == {"cn": True, "global": True}


def test_healthz_g2_healthy_but_all_inflight_full_is_503():
    # Go 源注释口径：healthy>0 但全占满在途时 chat 会 503，探活必须同口径 → 503。
    clock = FakeClock()
    p = pool_mod.Pool(clock=clock, fs=FakeFS(clock))
    p.set_max_in_flight(1)
    p.add("u1", "cn")
    assert p.acquire("u1") is True
    r = TestClient(_app(relay.FakeTransport(), account_pool=p)).get("/healthz")
    assert r.status_code == 503
    d = r.json()
    assert d["healthy"] == 1 and d["total"] == 1
    assert d["realm_servable"] == {"cn": False, "global": False}


def test_token_not_echoed(caplog):
    import logging
    with caplog.at_level(logging.DEBUG):
        r = _client(_app(relay.FakeTransport())).get("/status")
    assert r.status_code == 200 and TEST_KEY not in r.text and TEST_KEY not in caplog.text


def test_status_modules_and_writer_fail_closed(monkeypatch):
    for k in list(__import__("os").environ):
        if k.startswith("WB2A_"):
            monkeypatch.delenv(k, raising=False)
    r = _client(_app(relay.FakeTransport())).get("/status")
    b = r.json()
    assert b["mode"] == "prod" and b["relay_writer_owner"] == "go"
    assert b["writer"]["single_writer"] is True and "sha256=" in b["writer"]["receipt"]
    assert b["s4_modules"]["failover_stream"]["4xx_flush_no_commit"] is True
    assert b["s4_modules"]["writer_owner"]["owner"] == "go"
    assert "relay" in b and "wired" in b["relay"]


def test_shadow_debug_default_404_and_needs_auth(monkeypatch):
    app = _app(relay.FakeTransport())
    monkeypatch.delenv("SHADOW_DEBUG", raising=False)
    assert _client(app).get("/_shadow/selfcheck").status_code == 404
    monkeypatch.setenv("SHADOW_DEBUG", "1")
    assert TestClient(app).get("/_shadow/selfcheck").status_code == 401
    assert _client(app).get("/_shadow/selfcheck").status_code == 200


@pytest.mark.parametrize("env,expect_port,expect_prod", [
    ({}, 18000, False),
    ({"WB2A_PROD": "1"}, None, None),
    ({"WB2A_PROD": "1", "WB2A_PROD_GO": "1"}, 8900, True),
])
def test_port_gate(monkeypatch, env, expect_port, expect_prod):
    for k in ("WB2A_PROD", "WB2A_PROD_GO"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    if expect_port is None:
        with pytest.raises(SystemExit):
            prod_server.resolve_listen(_cfg())
    else:
        host, port, is_prod = prod_server.resolve_listen(_cfg())
        assert port == expect_port and is_prod is expect_prod and port not in prod_server._NEVER_BIND


# ---------------------------------------------------------------- P0-1 多 provider 分发 ----------------------------------------------------------------
def test_real_upstream_body_and_usage_passthrough():
    t = relay.FakeTransport(relay.Response(200, JSON_OK, {"Content-Type": ["application/json"]}))
    r = _client(_app(t)).post("/v1/chat/completions", json=_msg())
    assert r.status_code == 200
    b = r.json()
    assert b["choices"][0]["message"]["content"] == "REAL"  # 非合成 OK
    assert b["usage"]["total_tokens"] == 12                   # 真实 usage 透传
    assert r.headers["X-S4-Provider"] == "trae"
    assert len(t.calls) == 1 and t.calls[0]["method"] == "POST"


def test_sse_real_frames_model_rewrite_and_done():
    t = relay.FakeTransport(relay.Response(200, SSE, {"Content-Type": ["text/event-stream"]},
                                           chunks=tuple(x + b"\n\n" for x in SSE.split(b"\n\n") if x)))
    r = _client(_app(t)).post("/v1/chat/completions", json=_msg(stream=True))
    assert r.status_code == 200 and "text/event-stream" in r.headers["content-type"]
    text = r.text
    assert text.startswith("data: ")
    assert '"content":"A"' in text and '"content":"B"' in text  # 真实帧逐字透传
    assert text.rstrip().endswith("[DONE]")
    assert "glm-5.3-real" not in text and '"model":"glm-5.3"' in text  # model 回写别名
    assert text.count('"finish_reason":"stop"') == 1


def test_model_by_provider_rewrite_in_request():
    """发给 trae 的 body.model 必须是 model_by_provider.trae，不是别名。"""
    aliases = {"glm-5.3": {"providers": ["trae"],
                           "model_by_provider": {"trae": "glm-5.3-upstream"},
                           "model": "glm-5.3"}}
    t = relay.FakeTransport(relay.Response(200, JSON_OK, {"Content-Type": ["application/json"]}))
    r = _client(_app(t, _cfg(aliases=aliases))).post("/v1/chat/completions", json=_msg())
    assert r.status_code == 200
    sent = json.loads(base64.b64decode(t.calls[0]["body_b64"]))
    assert sent["model"] == "glm-5.3-upstream"
    assert sent["messages"] == [{"role": "user", "content": "hi"}]  # 其余字段原样


def test_relay_exhausted_does_not_block_trae():
    """relay 健康度=0 + providers=[relay,trae] → 跳过 relay 直接走 trae。"""
    aliases = {"glm-5.3": {"providers": ["relay", "trae"], "failover": True}}
    dead_state = {"endpoints": [{"name": "dead", "base_url": "https://dead/v1", "model_map": {},
                                 "keys": [{"fingerprint": relay.fingerprint("k"), "key": "k",
                                           "cool_until": "2099-01-01T00:00:00Z", "consec_fails": 0}]}]}
    pool = _pool(dead_state)
    assert pool.health()[0] == 0
    t = relay.FakeTransport(relay.Response(200, JSON_OK, {"Content-Type": ["application/json"]}))
    r = _client(_app(t, _cfg(aliases=aliases), pool)).post("/v1/chat/completions", json=_msg())
    assert r.status_code == 200 and r.headers["X-S4-Provider"] == "trae"
    # relay 未发任何请求（FakeTransport 只有 1 次调用，发给 trae 8000）
    assert len(t.calls) == 1 and "127.0.0.1:8000" in t.calls[0]["url"]


def test_failover_trae_429_then_relay_success():
    """providers=[trae,relay]，trae 429 → 切 relay 成功（多候选 failover）。"""
    aliases = {"glm-5.3": {"providers": ["trae", "relay"], "failover": True}}
    trae_429 = relay.Response(429, b'{"error":{"code":"rate_limit"}}', {"Content-Type": ["application/json"]})
    relay_ok = relay.Response(200, JSON_OK, {"Content-Type": ["application/json"]})
    t = relay.FakeTransport([trae_429, relay_ok])
    r = _client(_app(t, _cfg(aliases=aliases))).post("/v1/chat/completions", json=_msg())
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "REAL"
    assert r.headers["X-S4-Provider"] == "relay" and len(t.calls) == 2


# ---------------------------------------------------------------- P0-2 空流不提交 200 ----------------------------------------------------------------
def test_empty_sse_body_never_200():
    """流式上游 200 但空 body → 不得 200 空流（SRV-S03）。"""
    t = relay.FakeTransport(relay.Response(200, b"", {"Content-Type": ["text/event-stream"]}, chunks=()))
    r = _client(_app(t)).post("/v1/chat/completions", json=_msg(stream=True))
    assert r.status_code != 200
    assert "data:" not in r.text and "[DONE]" not in r.text


def test_non_2xx_stream_returns_real_status():
    """流式上游 401 → 回真实 401，不是 200。"""
    t = relay.FakeTransport(relay.Response(401, b'{"error":{"code":"invalid_api_key"}}',
                                           {"Content-Type": ["application/json"]}))
    r = _client(_app(t)).post("/v1/chat/completions", json=_msg(stream=True))
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"


def test_tool_calls_only_stream_is_not_empty():
    """生产 /v1 端点：仅 tool_calls 的 SSE 是有效载荷，不得回 502 空流。"""
    body = (b'data: {"id":"c1","choices":[{"index":0,"delta":{"role":"assistant"},'
            b'"finish_reason":null}]}\n\n'
            b'data: {"id":"c1","choices":[{"index":0,"delta":{"tool_calls":[{'
            b'"index":0,"id":"call_probe_1","type":"function","function":{'
            b'"name":"get_weather","arguments":"{}"}}]},"finish_reason":null}]}\n\n'
            b'data: {"id":"c1","choices":[{"index":0,"delta":{},'
            b'"finish_reason":"tool_calls"}]}\n\n'
            b'data: [DONE]\n\n')
    t = relay.FakeTransport(relay.Response(200, body,
                                           {"Content-Type": ["text/event-stream"]}))
    r = _client(_app(t)).post("/v1/chat/completions", json=_msg(stream=True))
    assert r.status_code == 200
    assert '"tool_calls"' in r.text and '"get_weather"' in r.text


def test_read_ops_do_not_change_relay_state():
    calls = []
    class RO:
        def exists(self, p): return True
        def read_bytes(self, p):
            calls.append(p)
            return b'{"endpoints":[]}'
        def write_bytes(self, *a): raise AssertionError("生产网关不得写状态")
    ro = RO()
    client = relay.Client(relay.Pool(relay.Options(state_file=""), clock=FakeClock(), fs=ro,
                                     state={"endpoints": []}), transport=relay.FakeTransport())
    app = prod_gateway.build_prod_app(_cfg(), client, ro, trae_transport=relay.FakeTransport())
    c = TestClient(app, headers={"Authorization": "Bearer " + TEST_KEY})
    c.get("/status"); c.get("/v1/models")
    assert all("write" not in str(p) for p in calls)
