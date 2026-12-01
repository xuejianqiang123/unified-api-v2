"""relay 管理端点组 P2 扩展测试（契约 §3.2 排序/探活/额度，随页尽力组）。

随测要点：reorder 空数组 400（坑 3）、key/test HTTP 恒 200、quota/refresh
502 message 取 quota.err、credential/clear 含清 token 缓存 + quota null。
"""
from __future__ import annotations

import json

from relay_harness import K1, build

from python_migration.unified_api import relay


# ---- P2：排序 ----


def test_p2_endpoint_priority_and_reorder(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    r = h.c.post("/api/panel/relay/endpoint/priority", json={"name": "epA", "priority": 5})
    assert r.status_code == 200 and r.json()["data"] == {"name": "epA", "priority": 5}
    r = h.c.post("/api/panel/relay/endpoint/reorder", json={"names": ["epB", "epA"]})
    assert r.status_code == 200
    assert r.json()["data"]["order"] == ["epB", "epA"]
    assert h.audit_lines(relay_only=True)[-1]["target"] == "epB,epA"


# ---- P2：额度查询账号 + 刷新 ----


def test_p2_quota_credential_clear(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    r = h.c.post("/api/panel/relay/quota/credential",
                 json={"name": "epA", "quota_user": "u1", "quota_pass": "p1"})
    assert r.status_code == 200 and r.json()["data"] == {"name": "epA", "quota_configured": True}
    ep = next(e for e in h.c.get("/api/panel/relay/status").json()["data"]["endpoints"]
              if e["name"] == "epA")
    assert ep["quota_configured"] is True
    r = h.c.post("/api/panel/relay/quota/credential/clear", json={"name": "epA"})
    assert r.status_code == 200 and r.json()["data"] == {"name": "epA", "quota_configured": False}
    ep = next(e for e in h.c.get("/api/panel/relay/status").json()["data"]["endpoints"]
              if e["name"] == "epA")
    assert ep["quota_configured"] is False and ep["quota"] is None  # 无配置时 null（§3.6）


def test_p2_quota_refresh_success_and_errors(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    assert h.c.post("/api/panel/relay/quota/credential",
                    json={"name": "epA", "quota_user": "u1", "quota_pass": "p1"}).status_code == 200
    h.ft.add(200, json.dumps(
        {"success": True, "data": {"access_token": "tok1"}}).encode())
    h.ft.add(200, json.dumps({"success": True, "data": {
        "level": {"name": "free", "window_limit": 10},
        "window_used": 2, "window_reset_in": 3600}}).encode())
    r = h.c.post("/api/panel/relay/quota/refresh", json={"name": "epA"})
    assert r.status_code == 200
    assert r.json()["data"]["quota"]["level_name"] == "free"  # FreeCallQuota 视图

    r = h.c.post("/api/panel/relay/quota/refresh", json={"name": "epZ"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "endpoint_not_found"
    r = h.c.post("/api/panel/relay/quota/refresh", json={"name": "epB"})
    assert r.status_code == 400 and "未配置" in r.json()["error"]["message"]


def test_p2_quota_refresh_upstream_error_502(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    assert h.c.post("/api/panel/relay/quota/credential",
                    json={"name": "epA", "quota_user": "u1", "quota_pass": "p1"}).status_code == 200
    h.ft.add(500, b"{}")  # 登录失败 → 上游错误
    r = h.c.post("/api/panel/relay/quota/refresh", json={"name": "epA"})
    assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_error"
    assert "登录失败" in r.json()["error"]["message"]  # message 取 quota.err（§3.2）


# ---- P2：key/test（真实最小请求，HTTP 恒 200）----


def test_p2_key_test_upstream_results_in_data(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    fp1 = relay.fingerprint(K1)
    h.ft.add(200, b"{}")
    r = h.c.post("/api/panel/relay/key/test", json={"fingerprint": fp1})
    assert r.status_code == 200
    assert r.json()["data"] == {"upstream_status": 200, "message": "OK"}

    h.ft.add(500, b'{"error":{"message":"boom"}}')
    r = h.c.post("/api/panel/relay/key/test", json={"fingerprint": fp1})
    assert r.status_code == 200 and r.json()["data"]["upstream_status"] == 500

    r = h.c.post("/api/panel/relay/key/test", json={"fingerprint": "0" * 16})
    assert r.status_code == 404 and r.json()["error"]["code"] == "key_not_found"
    assert [x["action"] for x in h.audit_lines(relay_only=True)] == \
           ["relay.key.test", "relay.key.test", "relay.key.test"]
