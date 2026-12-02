"""旧面板批3 A1-A8 trae 转发壳单测（纯 Python，照 P0-2 trae_admin.py 模式）。"""
from __future__ import annotations

import base64
import json

from fastapi import FastAPI
from starlette.testclient import TestClient

from python_migration.unified_api import relay
from python_migration.unified_api.panel.trae_proxy_api import build_trae_proxy_router

# A1-A5 trae 侧端点核实存在；A6-A8 trae 侧无端点
_WIRED = {
    "accounts": ("GET", "/api/accounts"),
    "overview": ("GET", "/api/overview"),
    "checkin-status": ("GET", "/api/checkin/status"),
    "accounts/remove": ("POST", "/api/accounts/remove"),
    "accounts/reorder": ("POST", "/api/accounts/reorder"),
}
_UNWIRED = ("import-local", "accounts/add", "login-url")


def _client(responses, *, enabled=True):
    tr = relay.FakeTransport(responses)
    def admin(method, path, payload):
        from python_migration.unified_api.relay import Request
        resp = tr.send(Request(url="http://trae" + path, method=method, headers={}, body=payload))
        return int(resp.status), resp.body
    app = FastAPI()
    app.include_router(build_trae_proxy_router(trae_admin=admin, trae_enabled=enabled))
    return TestClient(app, base_url="http://127.0.0.1:8900"), tr


def test_a1_a5_forward_path_method_payload_status_body():
    bodies = [
        b'{"success":true,"accounts":[]}', b'{"healthy":1}', b'{"checked_in":2}',
        b'{"success":true}', b'{"success":true,"order":["a"]}',
    ]
    c, tr = _client([relay.Response(200, b) for b in bodies])
    calls = [
        ("GET", "/api/panel/trae/accounts", None),
        ("GET", "/api/panel/trae/overview", None),
        ("GET", "/api/panel/trae/checkin-status", None),
        ("POST", "/api/panel/trae/accounts/remove", {"account_id": "a"}),
        ("POST", "/api/panel/trae/accounts/reorder", {"order": ["a", "b"]}),
    ]
    for method, url, body in calls:
        r = c.request(method, url, json=body) if body else c.request(method, url)
        assert r.status_code == 200
    for i, (key, (method, path)) in enumerate(_WIRED.items()):
        req = tr.calls[i]
        assert req["method"] == method and req["url"] == "http://trae" + path
    # POST payload 逐字透传
    assert json.loads(base64.b64decode(tr.calls[3]["body_b64"])) == {"account_id": "a"}
    assert json.loads(base64.b64decode(tr.calls[4]["body_b64"])) == {"order": ["a", "b"]}


def test_a1_a5_status_preserved_failure():
    c, _ = _client([relay.Response(404, b'{"success":false,"error":"not found"}')])
    r = c.get("/api/panel/trae/accounts")
    assert r.status_code == 404 and r.json()["error"] == "not found"


def test_a6_a8_missing_endpoint_honest_503():
    c, tr = _client([])  # 无 trae 端点可转发
    for key in _UNWIRED:
        method = "GET" if key == "login-url" else "POST"
        r = c.request(method, f"/api/panel/trae/{key}")
        assert r.status_code == 503 and r.json()["error"]["code"] == "endpoint_unavailable"
        assert "trae 侧缺端点" in r.json()["error"]["message"]
    assert not tr.calls  # 缺端点不发出站请求（不造假）


def test_trae_disabled_all_503():
    c, _ = _client([], enabled=False)
    from python_migration.unified_api.panel.trae_proxy_api import _ROUTES
    for key in ("accounts", "overview", "accounts/remove", "import-local", "login-url"):
        method = _ROUTES[key][0]
        r = c.request(method, f"/api/panel/trae/{key}")
        assert r.status_code == 503 and r.json()["error"]["code"] == "provider_unavailable"


def test_no_relay_json_touched(tmp_path):
    # 转发壳零本地写：不碰 relay.json
    rp = tmp_path / "relay.json"
    rp.write_text("{}")
    before = rp.read_bytes()
    c, _ = _client([relay.Response(200, b'{"success":true}')])
    c.post("/api/panel/trae/accounts/remove", json={"account_id": "a"})
    assert rp.read_bytes() == before
