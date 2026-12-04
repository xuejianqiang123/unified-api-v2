"""L5 四环 HTTP 层测试：/v1/stats → /v1/stats/reset（内存不碰 usage.json）→ /metrics。

环1 埋点、环2/3/4 的纯逻辑在 test_metrics / test_metrics_prom / test_usage_stats 已锁；
本文件只锁**接线**：路由注册、条件注册门、reset 只清内存、响应形状。

畏惧缺陷（变异定向）：
- /metrics 条件注册门失效（enabled 缺省/false 仍可抓）→ 缺省必须 404；
- /v1/stats/reset 误清 usage.json 账本（应只清进程内内存）→ 账本文件逐字节不变；
- /v1/stats 形状漂移（enabled/total/models）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import prod_config, prod_gateway, relay, shadow_auth  # noqa: E402
from python_migration.unified_api.testkit import ReadOnlyOsFS  # noqa: E402

TEST_KEY = "sk-prod-selftest-4c1d9e2a7b"
JSON_OK = (b'{"id":"c1","object":"chat.completion","model":"glm-5.3-upstream",'
           b'"choices":[{"index":0,"message":{"role":"assistant","content":"REAL"},'
           b'"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":2,'
           b'"total_tokens":12}}')


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch):
    monkeypatch.setattr(shadow_auth, "load_api_key", lambda: TEST_KEY)


class ReadOnlyFsMem:
    def exists(self, path): return False
    def read_bytes(self, path): return b"{}"


def _cfg(metrics=None):
    obj = {
        "listen": "127.0.0.1:8900", "api_key": TEST_KEY,
        "aliases": {"glm-5.3": {"providers": ["trae"], "model": "glm-5.3-upstream"}},
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"}},
        "pool": {"selection_mode": "priority"},
        "session_sticky": {"enabled": False},
    }
    if metrics is not None:
        obj["metrics"] = metrics
    return prod_config.load_prod_config(json.dumps(obj).encode())


def _pool():
    st = {"endpoints": [{
        "name": "up", "base_url": "https://up.example.com/v1", "model_map": {},
        "keys": [{"fingerprint": relay.fingerprint(UP_KEY), "key": UP_KEY,
                  "cool_until": "", "consec_fails": 0}],
    }]}
    return relay.Pool(relay.Options(state_file=""), clock=FakeClock(),
                      fs=ReadOnlyFsMem(), state=st)


UP_KEY = "sk-upstream-fake-01"


def _app(transport, cfg=None, ro_fs=None):
    cfg = cfg or _cfg()
    client = relay.Client(_pool(), transport=transport)
    return prod_gateway.build_prod_app(cfg, client, ro_fs or ReadOnlyFsMem(),
                                       trae_transport=transport)


def _client(app):
    return TestClient(app, headers={"Authorization": "Bearer " + TEST_KEY})


def _ok_transport():
    return relay.FakeTransport(relay.Response(
        200, JSON_OK, {"Content-Type": ["application/json"]}))


def _msg():
    return {"model": "glm-5.3", "stream": False,
            "messages": [{"role": "user", "content": "hi"}]}


# ---------------------------------------------------------------- 环2 /v1/stats ----------------------------------------------------------------
def test_v1_stats_shape_after_chat():
    c = _client(_app(_ok_transport()))
    assert c.post("/v1/chat/completions", json=_msg()).status_code == 200
    r = c.get("/v1/stats")
    assert r.status_code == 200
    # 响应=快照直出无 data 信封（prod_gateway:328 gojson.dumps(snap)，Go MetricsSnapshotOf 形状）。
    d = r.json()
    assert d["enabled"] is True
    assert d["total"]["requests"] == 1 and d["total"]["success"] == 1
    # 模型键=请求体 model 原文（Go logging.go:60 chatStat.model=parseModelFromBody）——
    # 别名入键；上游真名只进 G7 流水行 model，两账口径不同。
    assert d["models"][0]["model"] == "glm-5.3"
    assert "since" in d and "uptime_sec" in d


# ---------------------------------------------------------------- 环3 /v1/stats/reset ----------------------------------------------------------------
def test_v1_stats_reset_clears_memory():
    c = _client(_app(_ok_transport()))
    c.post("/v1/chat/completions", json=_msg())
    assert c.get("/v1/stats").json()["total"]["requests"] == 1
    assert c.post("/v1/stats/reset").status_code == 200
    d = c.get("/v1/stats").json()
    assert d["total"]["requests"] == 0 and d["models"] == []  # 内存清空


def test_v1_stats_reset_does_not_touch_usage_json(tmp_path):
    # base=tmp_path → usage 账本落 tmp_path/data/usage.json；reset 必须逐字节不碰它。
    usage = tmp_path / "data" / "usage.json"
    usage.parent.mkdir(parents=True)
    original = json.dumps({"day": "2026-01-01", "today_req": 42, "today_tokens": 7,
                           "total_req": 42, "total_tokens": 7,
                           "since": "2026-01-01T00:00:00"}, indent=2)
    usage.write_text(original, encoding="utf-8")
    c = _client(_app(_ok_transport(), ro_fs=ReadOnlyOsFS(base=tmp_path)))
    c.post("/v1/chat/completions", json=_msg())      # 环1 埋点 addReq（内存，不落盘）
    assert c.post("/v1/stats/reset").status_code == 200
    assert c.get("/v1/stats").json()["total"]["requests"] == 0  # stats 清了
    assert usage.read_text(encoding="utf-8") == original  # usage.json 账本未被触碰


# ---------------------------------------------------------------- 环4 /metrics 条件注册门 ----------------------------------------------------------------
def test_metrics_enabled_serves_prom_text():
    c = _client(_app(_ok_transport(), cfg=_cfg(metrics={"enabled": True})))
    r = c.get("/metrics")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert "wb2api_requests_total" in r.text          # 字符串拼接的 exposition
    assert "wb2api_stats_since_timestamp_seconds" in r.text


def test_metrics_disabled_is_404():
    c = _client(_app(_ok_transport(), cfg=_cfg(metrics={"enabled": False})))
    assert c.get("/metrics").status_code == 404


def test_metrics_absent_by_default_is_404():
    # enabled 缺省 false → 不注册（Go handler.go:88-90 同款），必须 404。
    c = _client(_app(_ok_transport(), cfg=_cfg(metrics=None)))
    assert c.get("/metrics").status_code == 404


# ------------------------------------------------ L3 回归 /v1/checkin/history ------------------------------------------------
def test_v1_checkin_history_wired_readonly(tmp_path):
    """Go checkin_history.go:233 对外只读端点已接线：回放 data/checkin.json，形状对齐
    CheckinHistoryResponse，不触发签到写、不消耗资格。"""
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    rec = {"started_at": "2026-12-03T01:00:00Z", "finished_at": "2026-12-03T01:01:00Z",
           "total": 2, "ok": 1, "already": 1, "fail": 0, "skipped": 0,
           "results": [{"uid": "u1", "status": "ok"}]}
    (data / "checkin.json").write_text(
        json.dumps({"version": 1, "records": [rec]}), encoding="utf-8")
    ro = ReadOnlyOsFS(base=tmp_path)
    c = _client(_app(_ok_transport(), ro_fs=ro))
    r = c.get("/v1/checkin/history")
    assert r.status_code == 200
    d = r.json()
    assert set(d) == {"server_now", "tz", "tz_offset_seconds", "today",
                      "enabled", "hours", "jitter_minutes", "records"}
    assert d["records"] == [rec]
    assert d["enabled"] is False and "next_fire_at" not in d  # 调度器未装配 → 诚实空态
    assert (data / "checkin.json").read_text(encoding="utf-8")  # 原文件未重写


def test_v1_checkin_history_requires_bearer():
    app = _app(_ok_transport())
    r = TestClient(app).get("/v1/checkin/history")  # 无 Authorization
    assert r.status_code == 401


def test_v1_checkin_history_ops_gate_group_key_403():
    """Go：签到历史含全部账号昵称/UID → 分组密钥 403（withOps）。"""
    group_key = "sk-group-scoped"
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": TEST_KEY,
        "aliases": {"glm-5.3": {"providers": ["trae"]}},
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"}},
        "pool": {"selection_mode": "priority"},
        "api_keys": [{"key": group_key, "name": "g", "groups": ["g1"]}],
    }).encode()
    cfg = prod_config.load_prod_config(raw)
    c = TestClient(_app(_ok_transport(), cfg=cfg),
                   headers={"Authorization": "Bearer " + group_key})
    r = c.get("/v1/checkin/history")
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
