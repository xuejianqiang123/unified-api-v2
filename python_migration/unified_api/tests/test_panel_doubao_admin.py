"""旧面板 P0-3 豆包本地导入转发壳单测（Go panel_accounts.go:415-424 逐字）。

如实标注：Python 侧 doubao2api/ 无 provider 实现、无 import-local 端点；生产恒 503，
本测试用注入 doubao_admin 验证转发壳语义（有 provider 时的行为），不造假成功。
"""
from __future__ import annotations

import base64
import json
from pathlib import Path

from fastapi import FastAPI
from starlette.testclient import TestClient

from python_migration.unified_api import relay
from python_migration.unified_api.panel.doubao_admin import (
    build_doubao_admin_router, http_doubao_admin)
from python_migration.unified_api.panel.gate import build_panel_state
from python_migration.unified_api.prod_config import ProdConfig
from python_migration.unified_api.prod_gateway import build_prod_app
from python_migration.unified_api.testkit import ReadOnlyOsFS

_PW = "pw-db-123"


def _client(tmp_path: Path):
    cfg = ProdConfig(listen="127.0.0.1:8900", api_key="k",
                     panel={"enabled": True, "auth": "admin:" + _PW})
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""), state={"endpoints": []}))
    state = build_panel_state(cfg, base=tmp_path)
    app = build_prod_app(cfg, rclient, ReadOnlyOsFS(base=None), panel_state=state)
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    c.post("/api/panel/login", json={"username": "admin", "password": _PW})
    return c


def test_local_import_without_profile_is_honest(tmp_path, monkeypatch):
    # 生产已注入本机只读导入（2026-12-04）；无 profile → 明确错误，不伪造成功。
    monkeypatch.setenv("DOUBAO_PROFILE_DIR", str(tmp_path / "no-such-profile"))
    c = _client(tmp_path)
    r = c.post("/api/panel/accounts/db/import-local", json={})
    assert r.status_code == 400 and r.json()["error"]["code"] == "doubao_profile_missing"
    assert "imported" not in r.json()  # 不伪造账号行


def test_forward_status_and_body_preserved():
    tr = relay.FakeTransport([relay.Response(200, b'{"ok":true,"imported":2}')])
    app = FastAPI()
    app.include_router(build_doubao_admin_router(
        doubao_admin=http_doubao_admin(tr, "http://doubao.local")))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    r = c.post("/api/panel/accounts/db/import-local")
    assert r.status_code == 200 and r.json() == {"ok": True, "imported": 2}
    req = tr.calls[0]
    assert req["url"] == "http://doubao.local/admin/accounts/import-local"
    assert req["method"] == "POST" and base64.b64decode(req["body_b64"]) == b""


def test_forward_failure_status_preserved():
    tr = relay.FakeTransport([relay.Response(409, b'{"error":"client running"}')])
    app = FastAPI()
    app.include_router(build_doubao_admin_router(
        doubao_admin=http_doubao_admin(tr, "http://x")))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    r = c.post("/api/panel/accounts/db/import-local")
    assert r.status_code == 409 and r.json()["error"] == "client running"


def test_transport_unreachable_502():
    class Boom:
        def send(self, req):
            raise OSError("no provider")
    app = FastAPI()
    app.include_router(build_doubao_admin_router(
        doubao_admin=http_doubao_admin(Boom(), "http://x")))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    r = c.post("/api/panel/accounts/db/import-local")
    assert r.status_code == 502


def test_no_relay_json_touched(tmp_path):
    rp = tmp_path / "data" / "relay.json"
    rp.parent.mkdir(exist_ok=True)
    rp.write_text("{}")
    before = rp.read_bytes()
    c = _client(tmp_path)
    c.post("/api/panel/accounts/db/import-local", json={})
    assert rp.read_bytes() == before
