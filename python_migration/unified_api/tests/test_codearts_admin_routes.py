"""CodeArts 删除/停用路由装配冒烟：路由真注册 + 端到端行为（不碰仓库真实数据）。

验证生产 build_prod_app 注入后：删除路由可达、toggle codearts 分支可达，
且未注入写口时诚实 503（不伪造成功）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from python_migration.unified_api import codearts_account_admin as adm
from python_migration.unified_api import vault
from python_migration.unified_api.panel.account_admin_api import build_account_admin_router


@pytest.fixture()
def base(tmp_path: Path):
    (tmp_path / "codearts").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / ".vaultkey").write_bytes(os.urandom(32))
    a = {"name": "ca-1", "access_key_id": "AK", "secret_access_key": "SK",
         "security_token": "ST", "expires_at": "2026-12-09T12:00:00Z",
         "refresh_token": "RT", "code_verifier": "CV", "dpop_private_key_jwk": {}}
    vault.write_file(str(tmp_path / "codearts" / "accounts.json"),
                     json.dumps({"accounts": [a]}).encode(),
                     key_path=str(tmp_path / "data" / ".vaultkey"))
    return tmp_path


class _State:
    audit = None


def _client(base, *, inject: bool):
    app = __import__("fastapi").FastAPI()
    app.include_router(adm.build_codearts_admin_router(
        _State(), writer_ok=lambda: True, base=base))
    app.include_router(build_account_admin_router(
        account_source=None, base=base,
        codearts_set_disabled=(lambda b, n, d: adm.set_disabled(b, n, d)) if inject else None))
    return TestClient(app)


def test_remove_route_registered_and_works(base):
    c = _client(base, inject=True)
    r = c.post("/api/panel/codearts/remove", json={"name": "ca-1"})
    assert r.status_code == 200
    assert r.json()["data"]["removed"] == "ca-1"
    assert adm.active_credential(base) is None


def test_remove_route_missing_404(base):
    c = _client(base, inject=True)
    r = c.post("/api/panel/codearts/remove", json={"name": "ghost"})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"


def test_toggle_codearts_route(base):
    c = _client(base, inject=True)
    r = c.post("/api/panel/accounts/codearts/ca-1/toggle", json={"disabled": True})
    assert r.status_code == 200
    assert r.json()["data"]["disabled"] is True
    assert adm.read_disabled(base) == {"ca-1"}
    r2 = c.post("/api/panel/accounts/codearts/ca-1/toggle", json={"disabled": False})
    assert r2.json()["data"]["disabled"] is False
    assert adm.read_disabled(base) == set()


def test_toggle_codearts_uninjected_503(base):
    c = _client(base, inject=False)
    r = c.post("/api/panel/accounts/codearts/ca-1/toggle", json={"disabled": True})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "provider_unavailable"


def test_writer_not_owner_rejects(base):
    import fastapi
    app = fastapi.FastAPI()
    app.include_router(adm.build_codearts_admin_router(
        _State(), writer_ok=lambda: False, base=base))
    c = TestClient(app)
    r = c.post("/api/panel/codearts/remove", json={"name": "ca-1"})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "writer_not_owner"
    assert adm.active_credential(base)["name"] == "ca-1"


def test_prod_app_routes_registered(base, tmp_path):
    """生产装配 build_prod_app 后新路由真可达（防纸面接线）。"""
    from python_migration.unified_api import prod_config, relay
    from python_migration.unified_api.panel.gate import build_panel_state
    from python_migration.unified_api.prod_gateway import build_prod_app
    from python_migration.unified_api.testkit import ReadOnlyOsFS

    pw = "pw-good-123"
    cfg = prod_config.ProdConfig(listen="127.0.0.1:8900", api_key="test-api-key",
                                 panel={"enabled": True, "auth": "admin:" + pw})
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""), state={"endpoints": []}))
    state = build_panel_state(cfg, base=base)
    app = build_prod_app(cfg, rclient, ReadOnlyOsFS(base=None), panel_state=state)
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    assert c.post("/api/panel/login", json={"username": "admin", "password": pw}).status_code == 200
    # 生产 harness 是影子只读（writer_ok=False）→ 删除须被护栏 503 拒绝，
    # 不是 404（404 说明路由没注册）。这同时验证 fail-closed 写口纪律。
    r = c.post("/api/panel/codearts/remove", json={"name": "ca-1"})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "writer_not_owner"
    # toggle 走通用路由的 codearts 分支，真写独立 disabled.json。
    r2 = c.post("/api/panel/accounts/codearts/ca-1/toggle", json={"disabled": True})
    assert r2.status_code == 200
    assert r2.json()["data"]["disabled"] is True
    assert adm.read_disabled(base) == {"ca-1"}
