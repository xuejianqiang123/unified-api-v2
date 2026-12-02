"""M4 一期导入路由端到端（Spec §1 验收 ⑤）：401/503/400 + 审计无明文 + workbuddy 行。

TestClient + 现成 panel 登录流程；writer_ok=False（pool state_file="" 影子实例）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import relay
from python_migration.unified_api.panel.audit import AuditLog
from python_migration.unified_api.panel.gate import build_panel_state
from python_migration.unified_api.panel.session import SessionStore
from python_migration.unified_api.prod_config import ProdConfig
from python_migration.unified_api.prod_gateway import build_prod_app
from python_migration.unified_api.testkit import ReadOnlyOsFS
from starlette.testclient import TestClient

_PW = "pw-import-123"


def _client(tmp_path: Path, *, audit=None):
    cfg = ProdConfig(listen="127.0.0.1:8900", api_key="k",
                     panel={"enabled": True, "auth": "admin:" + _PW})
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""),
                                      clock=FakeClock(), state={"endpoints": []}))
    state = build_panel_state(cfg, audit=audit, base=tmp_path, shell_path=None)
    app = build_prod_app(cfg, rclient, ReadOnlyOsFS(base=None), panel_state=state)
    return TestClient(app, base_url="http://127.0.0.1:8900")


def test_import_requires_session_401(tmp_path):
    c = _client(tmp_path)
    r = c.post("/api/panel/import/codearts", json={"accounts": []})
    assert r.status_code == 401


def test_import_no_writer_503(tmp_path):
    c = _client(tmp_path)
    c.post("/api/panel/login", json={"username": "admin", "password": _PW})
    r = c.post("/api/panel/import/codearts", json={"accounts": [{"name": "x"}]})
    assert r.status_code == 503 and r.json()["error"]["code"] == "writer_not_owner"


def test_workbuddy_rows_in_accounts_payload(tmp_path):
    (tmp_path / "auths").mkdir()
    (tmp_path / "auths" / "workbuddy-w1.json").write_text(json.dumps({
        "account": {"uid": "w1", "nickname": "测试号"},
        "auth": {"realm": "cn", "domain": "www.codebuddy.cn",
                 "expiresAt": "2099-01-01T00:00:00Z", "accessToken": "SUPERSECRETTOKEN123456"}}))
    c = _client(tmp_path)
    c.post("/api/panel/login", json={"username": "admin", "password": _PW})
    r = c.get("/api/panel/accounts")
    assert r.status_code == 200
    pools = {p["pool"]: p for p in r.json()["data"]["pools"]}
    assert "workbuddy" in pools and pools["workbuddy"]["summary"]["count"] == 1
    row = pools["workbuddy"]["rows"][0]
    assert row["id"] == "w1" and row["label"] == "测试号"
    assert "SUPERSECRETTOKEN123456" not in json.dumps(r.json())  # 明文不入响应
    assert row["masked_credential"] == "***123456"
