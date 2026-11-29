"""S4-2 影子服务验收（team-lead 拍板 18000）：§3 全绿 + 无伪造通过。

运行：``pytest python_migration/unified_api/tests/test_shadow_server.py -q``
不绑定端口、不 import 生产 8000 app、不改 data/。
"""
import hashlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import shadow_server as ss  # noqa: E402

# 仅测试假 key，非生产密钥；用 fixture 隔离生产 config.json 的 api_key。
TEST_KEY = "sk-shadow-selftest-9f3a1b7c2e"


@pytest.fixture(autouse=True)
def _fixed_test_key(monkeypatch):
    """把鉴权 key 来源固定为测试假 key；任何用例都不读生产 config。"""
    monkeypatch.setattr(ss.shadow_auth, "load_api_key", lambda: TEST_KEY)


# 带正确 key 的默认 client（覆盖既有 §3 验收面）；裸 client 用于鉴权三态。
client = TestClient(ss.app, headers={"Authorization": "Bearer " + TEST_KEY})
_raw_client = TestClient(ss.app)
_wrong_client = TestClient(ss.app, headers={"Authorization": "Bearer wrong-key"})
_RELAY = _ROOT / "data" / "relay.json"


def _sha() -> str:
    return hashlib.sha256(_RELAY.read_bytes()).hexdigest()


def test_healthz():
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_models_has_context_window():
    r = client.get("/v1/models")
    assert r.status_code == 200
    data = r.json()["data"]
    assert data and all(m["context_window"] > 0 for m in data)


def test_chat_nonstream_choices_and_finish_reason():
    r = client.post("/v1/chat/completions", json={"model": "glm-5.3", "stream": False})
    assert r.status_code == 200
    body = r.json()
    assert body["choices"] and body["choices"][0]["finish_reason"] == "stop"
    assert body["model"] == "glm-5.3"
    assert "X-S4-Failclass" in r.headers


def test_chat_sse_first_byte_unique_finish_done():
    r = client.post("/v1/chat/completions", json={"model": "glm-5.3", "stream": True})
    assert r.status_code == 200 and "text/event-stream" in r.headers["content-type"]
    text = r.text
    assert text.startswith("data: ")                 # 首字节
    assert text.count('"finish_reason":"stop"') == 1  # 唯一 finish_reason
    assert text.rstrip().endswith("[DONE]")           # [DONE]
    assert "__SHADOW_INTERNAL__" not in text          # model 回写别名
    assert '"model":"glm-5.3"' in text


def test_tool_request_delta_content_increments():
    r = client.post("/v1/chat/completions", json={
        "model": "glm-5.3", "stream": True,
        "tools": [{"type": "function", "function": {"name": "get_weather"}}],
    })
    text = r.text
    assert '[工具]' in text
    assert '"finish_reason":"tool_calls"' in text and text.count("finish_reason") >= 1
    assert text.count('"finish_reason":"tool_calls"') == 1
    # delta.content 前缀恒含 [工具] 且逐字增长
    import re
    contents = re.findall(r'"content":"(\[工具\][^"]*)"', text)
    assert len(contents) >= 2
    assert contents == sorted(contents, key=len)
    assert all(c.startswith("[工具]") for c in contents)
    assert r.headers["X-Tool-Capability-Check"] == "not-checked"  # 不伪造通过
    assert client.get("/status").json()["tool_capable_check"] == "未检查"


def test_no_double_stream_crosstalk():
    a = client.post("/v1/chat/completions", json={"model": "glm-5.3", "stream": True}).text
    b = client.post("/v1/chat/completions", json={"model": "kimi-k3", "stream": True}).text
    assert '"model":"glm-5.3"' in a and '"model":"kimi-k3"' not in a
    assert '"model":"kimi-k3"' in b and '"model":"glm-5.3"' not in b


def test_status_relay_and_writer_owner():
    r = client.get("/status")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and "relay" in body
    assert body["relay_writer_owner"] in ("go", "python")
    assert body["writer"]["single_writer"] is True
    assert "sha256=" in body["writer"]["receipt"]
    assert body["tool_capable_check"] == "未检查"
    assert body["s4_modules"]["failover_stream"]["4xx_flush_no_commit"] is True
    assert body["s4_modules"]["failclass"]["bad_request_retryable"] is False


def test_read_ops_do_not_change_relay_hash():
    before = _sha()
    for p in ("/healthz", "/v1/models", "/status"):
        assert client.get(p).status_code == 200
    client.post("/v1/chat/completions", json={"model": "glm-5.3", "stream": False})
    client.post("/v1/chat/completions", json={"model": "glm-5.3", "stream": True})
    assert _sha() == before


def test_writer_default_fail_closed_go(monkeypatch):
    for k in list(ss.os.environ):
        if k.startswith("WB2A_"):
            monkeypatch.delenv(k, raising=False)
    d = ss._writer_decision()
    assert d.owner == "go"


def test_writer_explicit_python_only(monkeypatch):
    monkeypatch.setenv("WB2A_RELAY_WRITER", "python")
    d = ss._writer_decision()
    assert d.owner == "python"


def test_writer_kill_switch_forces_go(monkeypatch):
    monkeypatch.setenv("WB2A_RELAY_WRITER", "python")
    monkeypatch.setenv("WB2A_PY_TAKEOVER_KILL", "on")
    d = ss._writer_decision()
    assert d.owner == "go" and d.kill_switch is True


def test_main_rejects_production_ports(monkeypatch):
    for bad in (8000, 8900, 8909):
        monkeypatch.setenv("SHADOW_PORT", str(bad))
        with pytest.raises(SystemExit):
            ss.main()


@pytest.mark.parametrize("p", ["/healthz", "/v1/models", "/status"])
def test_no_plaintext_secret_in_read_endpoints(p):
    text = client.get(p).text
    for marker in ('"access_token"', "Bearer ", '"key":"sk-'):
        assert marker not in text
    import re
    for real in re.findall(r'"key"\s*:\s*"(sk-[A-Za-z0-9_-]{10,})"', _RELAY.read_text(encoding="utf-8")):
        assert real not in text


# ---------------------------------------------------------------- P1 withAuth ----------------------------------------------------------------
_PROTECTED = [
    ("get", "/v1/models", None),
    ("get", "/status", None),
    ("post", "/v1/chat/completions", {"model": "glm-5.3", "stream": False}),
]


def test_healthz_public_without_key():
    r = _raw_client.get("/healthz")  # 裸 client，无 Authorization
    assert r.status_code == 200 and r.json() == {"status": "ok"}


@pytest.mark.parametrize("method,path,body", _PROTECTED)
def test_no_key_returns_401(method, path, body):
    r = getattr(_raw_client, method)(path, json=body) if body else getattr(_raw_client, method)(path)
    assert r.status_code == 401
    err = r.json()["error"]
    assert err["code"] == "invalid_api_key" and err["type"] == "api_error"
    assert "missing or invalid API key" in err["message"]


@pytest.mark.parametrize("method,path,body", _PROTECTED)
def test_wrong_key_returns_401(method, path, body):
    r = (getattr(_wrong_client, method)(path, json=body) if body
         else getattr(_wrong_client, method)(path))
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"


@pytest.mark.parametrize("method,path,body", _PROTECTED)
def test_correct_key_returns_200(method, path, body):
    r = (getattr(client, method)(path, json=body) if body
         else getattr(client, method)(path))
    assert r.status_code == 200


def test_token_not_echoed_in_response(caplog):
    import logging
    with caplog.at_level(logging.DEBUG):
        r = client.get("/status")
    assert r.status_code == 200
    assert TEST_KEY not in r.text
    assert TEST_KEY not in caplog.text          # 日志无 token
    for authz in ("Bearer " + TEST_KEY, TEST_KEY):
        assert authz not in r.text
    assert "Authorization" not in caplog.text   # 中间件不记录鉴权头


def test_auth_constant_time_helper():
    sa = ss.shadow_auth
    assert sa.auth_ok("Bearer " + TEST_KEY) is True
    assert sa.auth_ok("Bearer wrong-key") is False
    assert sa.auth_ok(TEST_KEY) is False                 # 缺 Bearer 前缀
    assert sa.auth_ok("Basic " + TEST_KEY) is False      # 非 Bearer 方案
    assert sa.auth_ok("Bearer ") is False                # 空 key


def test_missing_key_fails_closed(monkeypatch):
    monkeypatch.setattr(ss.shadow_auth, "load_api_key", lambda: "")
    r = _raw_client.get("/status")
    assert r.status_code == 401  # 读不到 key 不放行（比现网更严）


def test_debug_route_disabled_by_default(monkeypatch):
    monkeypatch.delenv("SHADOW_DEBUG", raising=False)
    r = client.get("/_shadow/selfcheck")  # 即便带正确 key，默认也 404
    assert r.status_code == 404


def test_debug_route_enabled_still_needs_auth(monkeypatch):
    monkeypatch.setenv("SHADOW_DEBUG", "1")
    assert _raw_client.get("/_shadow/selfcheck").status_code == 401
    r = client.get("/_shadow/selfcheck")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert "sse_first_byte_commit" in r.json()["checks"]


def test_writer_still_fail_closed_go_after_auth(monkeypatch):
    for k in list(ss.os.environ):
        if k.startswith("WB2A_"):
            monkeypatch.delenv(k, raising=False)
    assert ss._writer_decision().owner == "go"
