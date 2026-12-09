"""Trae 本机导入 + 粘贴凭证恢复（Go panel_trae.go:221-262 语义平移）。

注入 `local_import` 缝：import-local 走本机只读解密（traecn）→ POST 8000 /api/web-auth；
accounts/add 走用户手动 JWT → POST 8000 /api/web-auth。缺注入仍诚实 503（不造假）。

红线：只读 storage.json、不逆向签名（仅移植已有 Go 算法）、明文 token 不落日志、
不碰签到写（积分刷新只调 8000 既有只读端点，不写签到）。
"""
from __future__ import annotations

import json

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

from python_migration.unified_api.panel import trae_proxy_api


def _client(local_import=None):
    app = FastAPI()
    app.include_router(trae_proxy_api.build_trae_proxy_router(
        trae_admin=lambda m, p, b: (200, b'{"ok":true}'),
        trae_enabled=True, local_import=local_import))
    return TestClient(app, base_url="http://127.0.0.1:8900")


def test_import_local_without_injection_honest_503():
    r = _client().post("/api/panel/trae/import-local", json={})
    assert r.status_code == 503
    assert r.json()["error"]["code"] in ("endpoint_unavailable", "provider_unavailable")


def test_import_local_with_injection():
    calls = []

    def fake():
        calls.append(1)
        return 200, json.dumps({"ok": True, "edition": "cn", "credits_refresh": "ok"}).encode()

    r = _client(local_import=fake).post("/api/panel/trae/import-local", json={})
    assert r.status_code == 200
    assert r.json()["ok"] is True and r.json()["edition"] == "cn"
    assert len(calls) == 1


def test_import_local_injection_failure_preserved():
    def fake():
        return 400, json.dumps({"ok": False, "error": {"code": "trae_local_auth_failed"}}).encode()

    r = _client(local_import=fake).post("/api/panel/trae/import-local", json={})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "trae_local_auth_failed"


def test_accounts_add_without_injection_honest_503():
    r = _client().post("/api/panel/trae/accounts/add", json={"token": "jwt"})
    assert r.status_code == 503


def test_accounts_add_with_injection_gets_payload():
    seen = {}

    def fake(payload: bytes):
        seen["payload"] = json.loads(payload)
        return 200, json.dumps({"ok": True}).encode()

    app = FastAPI()
    app.include_router(trae_proxy_api.build_trae_proxy_router(
        trae_admin=lambda m, p, b: (200, b"{}"), trae_enabled=True,
        accounts_add=fake))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    r = c.post("/api/panel/trae/accounts/add", json={"token": "jwt", "label": "L"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert seen["payload"] == {"token": "jwt", "label": "L"}


def test_no_checkin_write_in_source():
    # checkin-status 是既有只读转发；红线是禁止新增签到写端点。
    src = open(trae_proxy_api.__file__, encoding="utf-8").read()
    assert "/api/panel/trae/checkin\"" not in src  # 无签到写路由
    assert "checkin/all" not in src
