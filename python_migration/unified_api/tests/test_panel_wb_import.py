"""旧面板 P0-1 workbuddy 导入照 Go 移植单测（panel_accounts.go:108-205 逐字）。"""
from __future__ import annotations

import json
import os
from pathlib import Path

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import hotreload, relay
from python_migration.unified_api.panel.gate import build_panel_state
from python_migration.unified_api.panel.wb_import import (
    normalize_wb_credential, save_wb_credential)
from python_migration.unified_api.prod_config import ProdConfig
from python_migration.unified_api.prod_gateway import build_prod_app
from python_migration.unified_api.testkit import ReadOnlyOsFS
from starlette.testclient import TestClient

_PW = "pw-wbimport-123"


def _client(tmp_path: Path):
    cfg = ProdConfig(listen="127.0.0.1:8900", api_key="k",
                     panel={"enabled": True, "auth": "admin:" + _PW})
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""),
                                      state={"endpoints": []}))
    state = build_panel_state(cfg, base=tmp_path)
    app = build_prod_app(cfg, rclient, ReadOnlyOsFS(base=None), panel_state=state)
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    c.post("/api/panel/login", json={"username": "admin", "password": _PW})
    return c


def _doc(path: Path):
    return json.loads(path.read_bytes())


def test_save_wb_credential_doc_structure_exact_go(tmp_path):
    cred = {"access_token": "TOKEN123456789", "refresh_token": "RT",
            "expires_at": 1795967587000, "domain": "www.codebuddy.cn", "realm": "global",
            "uid": "u1", "nickname": "测试号"}
    name = save_wb_credential(cred, tmp_path / "auths")
    assert name == "workbuddy-u1.json"
    p = tmp_path / "auths" / name
    assert set(_doc(p)) == {"auth", "account"}
    assert set(_doc(p)["auth"]) == {"accessToken", "refreshToken", "expiresAt", "domain", "realm"}
    assert set(_doc(p)["account"]) == {"uid", "nickname"}
    a = _doc(p)["auth"]
    assert a["accessToken"] == "TOKEN123456789" and a["expiresAt"] == 1795967587  # ms→s
    assert a["realm"] == "global" and a["domain"] == "www.codebuddy.cn"
    assert _doc(p)["account"] == {"uid": "u1", "nickname": "测试号"}
    assert p.stat().st_mode & 0o777 in (0o600, 0o666)  # Windows stat 限制；chmod 0600 已设
    assert (tmp_path / "auths").is_dir()


def test_uid_derived_from_access_token_and_realm_default():
    cred = {"access_token": "ABCDEFGHIJKLMNOP"}
    c = normalize_wb_credential(cred)
    assert c["access_token"] == "ABCDEFGHIJKLMNOP"
    # 用 tmp 验证派生与默认 realm
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        name = save_wb_credential(cred, d)
        assert name == "workbuddy-import-ABCDEFGHIJKL.json"  # 前 12 字节（Go :122-127）
        assert _doc(Path(d) / name)["auth"]["realm"] == "cn"


def test_nested_auth_account_normalize():
    c = normalize_wb_credential({"auth": {"accessToken": "AT", "refreshToken": "RT",
                                           "expiresAt": 1000, "domain": "d", "realm": "global"},
                                 "account": {"uid": "n1", "nickname": "N"}})
    assert c["access_token"] == "AT" and c["uid"] == "n1" and c["nickname"] == "N"
    assert c["refresh_token"] == "RT" and c["realm"] == "global"


def test_expires_in_fallback_and_path_traversal():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        name = save_wb_credential({"access_token": "AT", "expires_in": 100}, d)
        exp = _doc(Path(d) / name)["auth"]["expiresAt"]
        assert exp > 0
    try:
        save_wb_credential({"access_token": "AT", "uid": "../evil"}, "/tmp/unused")
    except ValueError as e:
        assert "非法" in str(e)
    else:
        raise AssertionError("路径穿越 uid 未拒绝")


def test_route_single_and_array_and_errors(tmp_path):
    c = _client(tmp_path)
    # 空列表
    r = c.post("/api/panel/accounts/wb/import", content=b"[]")
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
    # 坏 JSON
    r = c.post("/api/panel/accounts/wb/import", content=b"not json")
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_json"
    # 单条
    r = c.post("/api/panel/accounts/wb/import", json={"access_token": "SINGLE12345", "uid": "s1"})
    assert r.status_code == 200 and r.json()["data"]["added"] == ["workbuddy-s1.json"]
    assert "每 5 秒自动加载" in r.json()["data"]["note"]
    # 数组：一条好一条坏 → added/failed 分类
    r = c.post("/api/panel/accounts/wb/import", json=[
        {"access_token": "GOOD123456", "uid": "g1"}, {"uid": "no-token"}])
    d = r.json()["data"]
    assert r.status_code == 200 and d["added"] == ["workbuddy-g1.json"]
    assert len(d["failed"]) == 1 and d["failed"][0].startswith("#2:")
    # 全失败 → 400 import_failed
    r = c.post("/api/panel/accounts/wb/import", json=[{"uid": "x"}])
    assert r.status_code == 400 and r.json()["error"]["code"] == "import_failed"


def test_authdirwatch_can_read_imported_file(tmp_path):
    c = _client(tmp_path)
    c.post("/api/panel/accounts/wb/import", json={"access_token": "WATCH123456", "uid": "w1"})
    f = tmp_path / "auths" / "workbuddy-w1.json"
    loaded = hotreload.auths_loader(str(tmp_path / "auths"))
    assert any(a["uid"] == "w1" for a in loaded)  # Go 同款目录扫描可读


def test_no_relay_json_touched(tmp_path):
    relay_path = tmp_path / "data" / "relay.json"
    relay_path.parent.mkdir(exist_ok=True)
    relay_path.write_text("{}")
    before = relay_path.read_bytes()
    c = _client(tmp_path)
    c.post("/api/panel/accounts/wb/import", json={"access_token": "NOTOUCH12", "uid": "n1"})
    assert relay_path.read_bytes() == before
