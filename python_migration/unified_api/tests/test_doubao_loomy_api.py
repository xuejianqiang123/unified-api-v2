"""旧面板批5 A10-A13 单测（纯 Python；doubao 诚实 503 + loomy 网关自管真做）。"""
from __future__ import annotations

import base64
import json
from pathlib import Path

from fastapi import FastAPI
from starlette.testclient import TestClient

from python_migration.unified_api import relay
from python_migration.unified_api.panel.doubao_admin_ext import (
    build_doubao_ext_router, http_doubao_admin_ext)
from python_migration.unified_api.panel.loomy_api import build_loomy_router

_DB_ROUTES = [
    ("POST", "/api/panel/accounts/db/remove"),
    ("POST", "/api/panel/accounts/db/cookie"),
    ("POST", "/api/panel/doubao/import-client"),
    ("POST", "/api/panel/doubao/import-profile"),
    ("POST", "/api/panel/doubao/login"),
]


def test_a10_a12_doubao_honest_503():
    app = FastAPI()
    app.include_router(build_doubao_ext_router(doubao_admin=None))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    for method, url in _DB_ROUTES:
        r = c.request(method, url, json={"name": "x"})
        assert r.status_code == 503 and r.json()["error"]["code"] == "provider_unavailable"


def test_a10_a12_injected_forward_status_body():
    tr = relay.FakeTransport([relay.Response(200, b'{"success":true}')])
    app = FastAPI()
    app.include_router(build_doubao_ext_router(
        doubao_admin=http_doubao_admin_ext(tr, "http://doubao.local")))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    r = c.post("/api/panel/accounts/db/remove", json={"name": "acc-1"})
    assert r.status_code == 200 and r.json()["success"] is True
    req = tr.calls[0]
    assert req["url"] == "http://doubao.local/admin/accounts/remove"
    assert json.loads(base64.b64decode(req["body_b64"])) == {"name": "acc-1"}


def _loomy_client(tmp_path: Path, accounts=None):
    lp = tmp_path / "loomy"
    lp.mkdir(exist_ok=True)
    f = lp / "accounts.json"
    if accounts is not None:
        f.write_text(json.dumps({"accounts": accounts}, ensure_ascii=False), encoding="utf-8")
    app = FastAPI()
    app.include_router(build_loomy_router(base=tmp_path))
    return TestClient(app, base_url="http://127.0.0.1:8900"), f


def test_a13_list_masks_cookie(tmp_path):
    acc = [{"name": "loomy-A", "cookie": "SUPERSECRET-COOKIE-123456", "created_at": 1700000000}]
    c, _ = _loomy_client(tmp_path, acc)
    r = c.get("/api/panel/loomy/accounts")
    assert r.status_code == 200 and r.json()["data"]["total"] == 1
    assert "SUPERSECRET-COOKIE-123456" not in r.text
    assert r.json()["data"]["accounts"][0]["credential"].startswith("***")


def test_a13_list_empty_honest(tmp_path):
    c, _ = _loomy_client(tmp_path)
    r = c.get("/api/panel/loomy/accounts")
    assert r.status_code == 200 and r.json()["data"] == {"total": 0, "accounts": []}


def test_a13_remove_three_step_and_404(tmp_path):
    acc = [{"name": "loomy-A", "cookie": "SECRET-A"}, {"name": "loomy-B", "cookie": "SECRET-B"}]
    c, f = _loomy_client(tmp_path, acc)
    r = c.post("/api/panel/loomy/remove", json={"name": "loomy-A"})
    assert r.status_code == 200 and r.json()["data"] == {"removed": "loomy-A", "total": 1}
    left = json.loads(f.read_text())["accounts"]
    assert [a["name"] for a in left] == ["loomy-B"]
    backup = list((tmp_path / "loomy" / ".trash").glob("accounts.json.*"))
    assert backup and "SECRET-A" in backup[0].read_text()  # .trash 备份含 cookie
    # 无账号 404 + 防穿越
    assert c.post("/api/panel/loomy/remove", json={"name": "nope"}).status_code == 404
    for bad in ("../evil", "a/b", "", ".."):
        assert c.post("/api/panel/loomy/remove", json={"name": bad}).status_code == 400


def test_a13_import_login_honest_503(tmp_path):
    c, _ = _loomy_client(tmp_path)
    for url in ("/api/panel/loomy/import-local", "/api/panel/loomy/login"):
        r = c.post(url, json={})
        assert r.status_code == 503 and r.json()["error"]["code"] == "endpoint_unavailable"
        assert "Python 侧未实现" in r.json()["error"]["message"]


def test_no_relay_json_touched(tmp_path):
    c, _ = _loomy_client(tmp_path, [{"name": "a", "cookie": "x"}])
    rp = tmp_path / "relay.json"
    rp.write_text("{}")
    before = rp.read_bytes()
    c.get("/api/panel/loomy/accounts")
    c.post("/api/panel/loomy/remove", json={"name": "a"})
    assert rp.read_bytes() == before
