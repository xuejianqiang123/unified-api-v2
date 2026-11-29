"""任务 #8：/v1/models 的 context_window 从真实 8000 /v1/models 映射取得。

覆盖：model_by_provider.trae / alias.model 映射、大小写不敏感精确匹配、真实 cw、
无假别名/假标识、上游不可用与无匹配时 fail-closed（不伪造 cw）。
FakeTransport 预设上游 /v1/models 响应，不打真实 8000；不改 data/ 与生产 config。
"""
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
    prod_config, prod_gateway, relay, shadow_auth,
)
from python_migration.unified_api.testkit import ReadOnlyOsFS  # noqa: E402

TEST_KEY = "sk-prod-selftest-4c1d9e2a7b"


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch):
    monkeypatch.setattr(shadow_auth, "load_api_key", lambda: TEST_KEY)


def _cfg(aliases):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": TEST_KEY,
        "aliases": aliases,
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
                      "relay": {"enabled": True, "state_file": "./data/relay.json"}},
        "pool": {"selection_mode": "priority"}, "session_sticky": {"enabled": True},
    }).encode()
    return prod_config.load_prod_config(raw)


class _RO:
    def exists(self, path): return False
    def read_bytes(self, path): return b"{}"


def _app(cfg, transport):
    pool = relay.Pool(relay.Options(state_file=""), clock=FakeClock(), fs=_RO(),
                      state={"endpoints": []})
    client = relay.Client(pool, transport=transport)
    return prod_gateway.build_prod_app(cfg, client, _RO(), trae_transport=transport)


def _client(app):
    return TestClient(app, headers={"Authorization": "Bearer " + TEST_KEY})


def _models_transport(rows):
    body = json.dumps({"object": "list", "data": rows}).encode()
    return relay.FakeTransport(relay.Response(200, body, {"Content-Type": ["application/json"]}))


def _aliases_with_mbp():
    return {
        "deepseek-v4-flash": {"providers": ["trae"], "model_by_provider": {"trae": "deepseek-v4.1-flash"}, "model": "deepseek-v4-flash"},
        "deepseek-v4-pro": {"providers": ["trae"], "model_by_provider": {"trae": "DeepSeek-V4-Pro"}, "model": "deepseek-v4-pro"},
        "glm-5.3": {"providers": ["trae"], "model_by_provider": {}, "model": "glm-5.3"},
        "glm-5.3-flash": {"providers": ["trae"], "model_by_provider": {"trae": "glm-5.3-flash"}, "model": "glm-5.3-flash"},
        "kimi-k3": {"providers": ["trae"], "model_by_provider": {}, "model": "kimi-k3"},
    }


def test_models_context_window_real_upstream_and_mapping():
    rows = [
        {"id": "deepseek-v4.1-flash", "context_window": 1000000},
        {"id": "DeepSeek-V4-Pro", "context_window": 1000000},
        {"id": "glm-5.3", "context_window": 262144},
        {"id": "glm-5.3-flash", "context_window": 1000000},
        {"id": "kimi-k3", "context_window": 131072},
        {"id": "other", "context_window": 999},
    ]
    r = _client(_app(_cfg(_aliases_with_mbp()), _models_transport(rows))).get("/v1/models")
    assert r.status_code == 200
    data = r.json()["data"]
    assert [m["id"] for m in data] == list(_aliases_with_mbp().keys())  # 恰 5 alias，无假别名
    cw = {m["id"]: m["context_window"] for m in data}
    assert cw == {"deepseek-v4-flash": 1000000, "deepseek-v4-pro": 1000000,
                  "glm-5.3": 262144, "glm-5.3-flash": 1000000, "kimi-k3": 131072}
    assert all(m["owned_by"] == "trae" for m in data)
    assert all(m["context_window_source"] == "upstream:8000" for m in data)
    assert all(m["context_window"] != 0 for m in data)


def test_models_context_window_case_insensitive_exact_match():
    rows = [{"id": "GLM-5.3", "context_window": 500000}]
    cfg = _cfg({"glm-5.3": {"providers": ["trae"],
                            "model_by_provider": {"trae": "glm-5.3"}, "model": "glm-5.3"}})
    r = _client(_app(cfg, _models_transport(rows))).get("/v1/models")
    assert r.json()["data"][0]["context_window"] == 500000


def test_models_no_shadow_placeholders():
    cfg = _cfg(_aliases_with_mbp())
    t = _models_transport([{"id": "deepseek-v4.1-flash", "context_window": 1000000}])
    text = _client(_app(cfg, t)).get("/v1/models").text
    for marker in ("shadow", "chatcmpl-shadow", "__SHADOW_INTERNAL__"):
        assert marker not in text


def test_models_upstream_unavailable_fail_closed():
    cfg = _cfg(_aliases_with_mbp())
    r = _client(_app(cfg, relay.FakeTransport())).get("/v1/models")  # 无预设响应 → 异常
    assert r.status_code == 200
    data = r.json()["data"]
    assert len(data) == 5
    assert all(m["context_window"] == 0 for m in data)
    assert all(m["context_window_source"] == "unavailable" for m in data)
    assert all(m["context_window"] != 1000000 for m in data)


def test_models_upstream_no_match_fail_closed():
    cfg = _cfg(_aliases_with_mbp())
    t = _models_transport([{"id": "completely-other", "context_window": 1000000}])
    data = _client(_app(cfg, t)).get("/v1/models").json()["data"]
    assert all(m["context_window"] == 0 and m["context_window_source"] == "unavailable" for m in data)
