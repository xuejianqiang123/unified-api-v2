"""旧面板批1 B1 workbuddy OAuth 单测（前端 index.html:2092-2132 协议）。

Python 侧无 login.exe → 生产未注入 oauth_runner 恒 503 oauth_unavailable（不造假）；
注入 runner 验 url/poll 协议；明文 authUrl 不记日志。
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI
from starlette.testclient import TestClient

from python_migration.unified_api.panel.gate import build_panel_state
from python_migration.unified_api.panel.wb_oauth import build_wb_oauth_router
from python_migration.unified_api.prod_config import ProdConfig
from python_migration.unified_api.prod_gateway import build_prod_app
from python_migration.unified_api.relay import Client, Options, Pool
from python_migration.unified_api.testkit import ReadOnlyOsFS

_PW = "pw-oauth-123"


def _prod_client(tmp_path: Path):
    cfg = ProdConfig(listen="127.0.0.1:8900", api_key="k",
                     panel={"enabled": True, "auth": "admin:" + _PW})
    state = build_panel_state(cfg, base=tmp_path)
    app = build_prod_app(cfg, Client(Pool(Options(state_file=""), state={"endpoints": []})),
                         ReadOnlyOsFS(base=None), panel_state=state)
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    c.post("/api/panel/login", json={"username": "admin", "password": _PW})
    return c


def test_prod_no_login_exe_503_url_and_poll(tmp_path):
    c = _prod_client(tmp_path)
    for path in ("/api/panel/accounts/wb/oauth/url", "/api/panel/accounts/wb/oauth/poll"):
        r = c.post(path, json={"realm": "cn"} if path.endswith("url") else {})
        assert r.status_code == 503 and r.json()["error"]["code"] == "oauth_unavailable"
        assert "login.exe" in r.json()["error"]["message"]


def _client_with_runner(runner):
    app = FastAPI()
    app.include_router(build_wb_oauth_router(oauth_runner=runner))
    return TestClient(app, base_url="http://127.0.0.1:8900")


def test_url_realm_protocol_and_default():
    calls = []
    class Runner:
        def url(self, realm):
            calls.append(realm)
            return "https://login.example/auth?x=1"
    c = _client_with_runner(Runner())
    r = c.post("/api/panel/accounts/wb/oauth/url", json={"realm": "global"})
    assert r.status_code == 200 and r.json()["data"]["auth_url"] == "https://login.example/auth?x=1"
    c.post("/api/panel/accounts/wb/oauth/url", json={"realm": "bad"})
    c.post("/api/panel/accounts/wb/oauth/url", json={})
    assert calls == ["global", "cn", "cn"]  # 非法/缺省默认 cn


def test_url_failure_502():
    class Runner:
        def url(self, realm):
            raise RuntimeError("login.exe failed")
    c = _client_with_runner(Runner())
    r = c.post("/api/panel/accounts/wb/oauth/url", json={})
    assert r.status_code == 502 and r.json()["error"]["code"] == "oauth_error"


def test_poll_success_and_pending(caplog):
    class Runner:
        def __init__(self): self.n = 0
        def poll(self):
            self.n += 1
            if self.n == 1:
                raise RuntimeError("not ready")
            return "uid-123"
    c = _client_with_runner(Runner())
    with caplog.at_level(logging.INFO):
        r1 = c.post("/api/panel/accounts/wb/oauth/poll", json={})
        r2 = c.post("/api/panel/accounts/wb/oauth/poll", json={})
    assert r1.status_code == 400 and r1.json()["error"]["code"] == "oauth_pending"
    assert r2.status_code == 200 and r2.json()["data"] == {"uid": "uid-123", "added": "uid-123"}
    assert "uid-123" not in caplog.text  # 明文 uid 不记日志


def test_no_relay_json_touched(tmp_path):
    rp = tmp_path / "data" / "relay.json"
    rp.parent.mkdir(exist_ok=True)
    rp.write_text("{}")
    before = rp.read_bytes()
    c = _prod_client(tmp_path)
    c.post("/api/panel/accounts/wb/oauth/url", json={"realm": "cn"})
    c.post("/api/panel/accounts/wb/oauth/poll", json={})
    assert rp.read_bytes() == before
