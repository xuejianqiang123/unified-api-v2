"""旧面板 P0-2 trae 启停转发壳单测（Go panel_trae.go:21-148 逐字）。"""
from __future__ import annotations

import json
from pathlib import Path

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import relay
from python_migration.unified_api.panel.gate import build_panel_state
from python_migration.unified_api.prod_config import ProdConfig
from python_migration.unified_api.prod_gateway import build_prod_app
from python_migration.unified_api.testkit import ReadOnlyOsFS
from starlette.testclient import TestClient

_PW = "pw-trae-123"


def _client(tmp_path: Path, *, trae_enabled: bool, base_url: str = "http://127.0.0.1:8000"):
    providers = {"trae": {"enabled": trae_enabled, "base_url": base_url}}
    cfg = ProdConfig(listen="127.0.0.1:8900", api_key="k", providers=providers,
                     panel={"enabled": True, "auth": "admin:" + _PW})
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""), state={"endpoints": []}))
    state = build_panel_state(cfg, base=tmp_path)
    app = build_prod_app(cfg, rclient, ReadOnlyOsFS(base=None), panel_state=state)
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    c.post("/api/panel/login", json={"username": "admin", "password": _PW})
    return c


def test_trae_disabled_503(tmp_path):
    c = _client(tmp_path, trae_enabled=False)
    r = c.post("/api/panel/trae/accounts/model-enabled", json={"account_id": "a1", "enabled": False})
    assert r.status_code == 503 and r.json()["error"]["code"] == "provider_unavailable"


def test_missing_id_and_non_bool_400(tmp_path):
    c = _client(tmp_path, trae_enabled=True)
    for body in ({"enabled": False}, {"account_id": "a1", "enabled": "false"},
                 {"account_id": "../bad", "enabled": True},
                 {"account_id": "x" * 129, "enabled": True}):
        r = c.post("/api/panel/trae/accounts/model-enabled", json=body)
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
    r = c.post("/api/panel/trae/accounts/model-enabled", content=b"not json")
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_json"


def test_forward_status_and_body_preserved(tmp_path):
    # 用注入 FakeTransport 打真实转发器：验路径/payload/status/body 保真（不经 build_prod_app）
    tr = relay.FakeTransport([relay.Response(200, b'{"success":true,"model_enabled":false}')])
    from python_migration.unified_api.panel.trae_admin import build_trae_admin_router, http_trae_admin
    admin = http_trae_admin(tr, "http://127.0.0.1:8000")
    cfg = ProdConfig(listen="127.0.0.1:8900", api_key="k",
                     panel={"enabled": True, "auth": "admin:" + _PW})
    state = build_panel_state(cfg, base=tmp_path)
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(build_trae_admin_router(trae_admin=admin, trae_enabled=True))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    r = c.post("/api/panel/trae/accounts/model-enabled",
               json={"account_id": "acc-1", "enabled": False})
    assert r.status_code == 200 and r.json() == {"success": True, "model_enabled": False}
    req = tr.calls[0]
    assert req["url"] == "http://127.0.0.1:8000/api/accounts/model-enabled"
    import base64
    assert json.loads(base64.b64decode(req["body_b64"])) == {"account_id": "acc-1", "enabled": False}


def test_forward_failure_status_preserved(tmp_path):
    from python_migration.unified_api.panel.trae_admin import build_trae_admin_router, http_trae_admin
    from fastapi import FastAPI
    tr = relay.FakeTransport([relay.Response(409, b'{"success":false,"error":"conflict"}')])
    app = FastAPI()
    app.include_router(build_trae_admin_router(
        trae_admin=http_trae_admin(tr, "http://x"), trae_enabled=True))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    r = c.post("/api/panel/trae/accounts/model-enabled", json={"account_id": "a", "enabled": True})
    assert r.status_code == 409 and r.json()["error"] == "conflict"  # status/body 保真


def test_no_relay_json_touched(tmp_path):
    rp = tmp_path / "data" / "relay.json"
    rp.parent.mkdir(exist_ok=True)
    rp.write_text("{}")
    before = rp.read_bytes()
    c = _client(tmp_path, trae_enabled=True)
    # trae admin 未真起，转发 502 也不该碰 relay.json
    c.post("/api/panel/trae/accounts/model-enabled", json={"account_id": "a", "enabled": False})
    assert rp.read_bytes() == before
