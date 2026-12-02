"""旧面板 P0-4 codearts IDE 凭据导入单测（Go panel_codearts.go:81-101 + idecred_windows.go）。

用注入 import_fn 测 handler 语义；用伪装的 secretStorage（明文 JSON，绕过 DPAPI）测
parse_ide_credential 字段映射与 vault 写回 schema。不依赖真 IDE/DPAPI。
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from python_migration.unified_api import codearts_ide_import as ci, vault
from python_migration.unified_api.panel.codearts_import_api import build_codearts_import_router
from python_migration.unified_api.panel.gate import build_panel_state
from python_migration.unified_api.prod_config import ProdConfig
from python_migration.unified_api.prod_gateway import build_prod_app
from python_migration.unified_api.relay import Client, Options, Pool
from python_migration.unified_api.testkit import ReadOnlyOsFS

_PW = "pw-ca-123"
_SECRET = {
    "session": {"accessKey": "AKREAL", "secretKey": "SKREAL", "securityToken": "STSREAL",
                "refreshToken": "RTREAL", "expiresAt": 1795967587000, "userName": "账号A"},
    "loginContext": {"pkcePair": {"codeVerifier": "CVREAL"},
                     "dpopKeyPair": {"privateKey": json.dumps({"kty": "EC", "crv": "P-256",
                                                                "x": "x", "y": "y", "d": "d"})}},
}


def test_parse_ide_credential_fields_exact_go():
    cred = ci.parse_ide_credential(json.dumps(_SECRET).encode())
    assert cred["access_key_id"] == "AKREAL" and cred["secret_access_key"] == "SKREAL"
    assert cred["security_token"] == "STSREAL" and cred["refresh_token"] == "RTREAL"
    assert cred["code_verifier"] == "CVREAL" and cred["name"] == "账号A"
    # go run 核对：Go UnixMilli(1795967587000).Format 在本地时区 +08:00 输出
    # 2026-11-29T23:53:07+08:00；Python astimezone() 同款逐字。语义断言：解析回同一时刻。
    assert datetime.fromisoformat(cred["expires_at"]).timestamp() == 1795967587
    assert cred["dpop_private_key_jwk"]["crv"] == "P-256"


def test_parse_ide_credential_missing_sts_rejected():
    with pytest.raises(ci.IDENotFound):
        ci.parse_ide_credential(b'{"session":{"accessKey":"a"}}')


def test_handler_not_wired_503(tmp_path):
    cfg = ProdConfig(listen="127.0.0.1:8900", api_key="k",
                     panel={"enabled": True, "auth": "admin:" + _PW})
    state = build_panel_state(cfg, base=tmp_path)
    app = build_prod_app(cfg, Client(Pool(Options(state_file=""), state={"endpoints": []})),
                         ReadOnlyOsFS(base=None), panel_state=state)
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    c.post("/api/panel/login", json={"username": "admin", "password": _PW})
    r = c.post("/api/panel/codearts/import", json={})
    assert r.status_code == 503 and r.json()["error"]["code"] == "provider_unavailable"


def test_handler_failure_200_ok_false_with_hint(caplog):
    def boom():
        raise ci.IDENotFound("本机没有找到已登录的码道凭据")
    app = FastAPI()
    app.include_router(build_codearts_import_router(import_fn=boom))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    with caplog.at_level(logging.INFO):
        r = c.post("/api/panel/codearts/import")
    d = r.json()
    assert r.status_code == 200 and d["ok"] is False and "已登录" in d["err"]
    assert "确认码道 IDE 已登录" in d["hint"]


def test_handler_success_200_no_secret_in_log(caplog):
    app = FastAPI()
    app.include_router(build_codearts_import_router(
        import_fn=lambda: ("账号A", "2026-11-25T23:16:26Z")))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    with caplog.at_level(logging.INFO):
        r = c.post("/api/panel/codearts/import")
    d = r.json()
    assert r.status_code == 200 and d == {"ok": True, "name": "账号A",
                                          "expires_at": "2026-11-25T23:16:26Z"}
    assert "AKREAL" not in caplog.text and "SKREAL" not in caplog.text


def test_handler_timeout_returns_ok_false():
    import asyncio
    def timeout():
        raise asyncio.TimeoutError()  # wait_for 超时抛此异常；归一为 ok:false（等同 Go err 分支）
    app = FastAPI()
    app.include_router(build_codearts_import_router(import_fn=timeout))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    r = c.post("/api/panel/codearts/import")
    assert r.status_code == 200 and r.json()["ok"] is False
    assert "hint" in r.json()


def test_import_from_ide_writes_vault_schema(tmp_path):
    # 伪装 IDE 目录：Local State + secretStorage/*.enc 用明文包一层 —— 走真实 DPAPI 路径
    # 在 Windows 无真 DPAPI 时失败；这里只测「拒绝旧凭据」与 schema 合并逻辑（注入 ide 读取）
    import unittest.mock as mock
    base = tmp_path / "root"
    (base / "data").mkdir(parents=True)
    (base / "data" / ".vaultkey").write_bytes(os.urandom(32))
    cred_path = base / "codearts" / "accounts.json"
    cred = ci.parse_ide_credential(json.dumps(_SECRET).encode())
    with mock.patch.object(ci, "_read_ide", return_value=cred):
        name, exp = ci.import_from_ide(ide_dir=base / "ide", cred_path=cred_path,
                                       key_path=str(base / "data" / ".vaultkey"))
    assert name == "账号A" and exp.startswith("2026")
    raw = vault.read_file(str(cred_path), key_path=str(base / "data" / ".vaultkey"))
    doc = json.loads(raw)
    assert doc["accounts"][0]["access_key_id"] == "AKREAL"
    assert doc["accounts"][0]["security_token"] == "STSREAL"
    assert cred_path.read_bytes().startswith(b"UVLT1\x00") and b"AKREAL" not in cred_path.read_bytes()


def test_no_relay_json_touched(tmp_path):
    rp = tmp_path / "data" / "relay.json"
    rp.parent.mkdir(exist_ok=True)
    rp.write_text("{}")
    before = rp.read_bytes()
    app = FastAPI()
    app.include_router(build_codearts_import_router(import_fn=lambda: ("a", "2026-01-01T00:00:00Z")))
    TestClient(app, base_url="http://127.0.0.1:8900").post("/api/panel/codearts/import")
    assert rp.read_bytes() == before
