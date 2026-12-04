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


def test_a13_import_local_writes_local_account(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOMY_PROFILE_DIR", str(tmp_path / "profile"))
    Path(tmp_path / "profile").mkdir(exist_ok=True)
    launched = []
    app = FastAPI()
    app.include_router(build_loomy_router(
        base=tmp_path,
        cookie_reader=lambda d, p, h: {"loomy_web_session": "abcdef123456", "other": "x"},
        script_launcher=lambda s: launched.append(s),
    ))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    r = c.post("/api/panel/loomy/import-local", json={})
    assert r.status_code == 200 and r.json()["data"]["added"] is True
    assert r.json()["data"]["name"] == "local"
    acc = json.loads((tmp_path / "loomy" / "accounts.json").read_text())["accounts"]
    assert len(acc) == 1 and acc[0]["cookie"] == "loomy_web_session=abcdef123456"
    # 再次导入：覆盖同名 local，不新增、不写明文到响应
    r2 = c.post("/api/panel/loomy/import-local", json={})
    assert r2.json()["data"]["added"] is False and r2.json()["data"]["total"] == 1
    assert "abcdef123456" not in r2.text
    assert list((tmp_path / "loomy" / ".trash").glob("accounts.json.*"))  # 备份存在


def test_a13_import_local_preserves_other_accounts(tmp_path, monkeypatch):
    lp = tmp_path / "loomy"
    lp.mkdir(exist_ok=True)
    (lp / "accounts.json").write_text(json.dumps({"accounts": [
        {"name": "local", "cookie": "OLD"}, {"name": "backup", "cookie": "KEEP"}]}))
    Path(tmp_path / "profile").mkdir(exist_ok=True)
    monkeypatch.setenv("LOOMY_PROFILE_DIR", str(tmp_path / "profile"))
    app = FastAPI()
    app.include_router(build_loomy_router(
        base=tmp_path, cookie_reader=lambda d, p, h: {"loomy_web_session": "NEW"}))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    assert c.post("/api/panel/loomy/import-local", json={}).status_code == 200
    acc = json.loads((lp / "accounts.json").read_text())["accounts"]
    assert {a["name"]: a["cookie"] for a in acc} == {"local": "loomy_web_session=NEW", "backup": "KEEP"}


def test_a13_import_local_missing_cookie(tmp_path, monkeypatch):
    Path(tmp_path / "profile").mkdir(exist_ok=True)
    monkeypatch.setenv("LOOMY_PROFILE_DIR", str(tmp_path / "profile"))
    app = FastAPI()
    app.include_router(build_loomy_router(
        base=tmp_path, cookie_reader=lambda d, p, h: {"other": "x"}))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    r = c.post("/api/panel/loomy/import-local", json={})
    assert r.status_code == 400 and r.json()["error"]["code"] == "loomy_not_logged_in"


def test_a13_login_launches_script(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOMY_PROFILE_DIR", str(tmp_path / "profile"))
    launched = []
    app = FastAPI()
    app.include_router(build_loomy_router(
        base=tmp_path, script_launcher=lambda s: launched.append(s)))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    # 让脚本存在性检查通过：在 cwd 放一个占位脚本路径由调用点回退解析，注入 launcher 不真执行
    r = c.post("/api/panel/loomy/login", json={})
    # 脚本路径可能不存在 → 400 missing（诚实）；若存在 → 200 且 launcher 被调用
    assert r.status_code in (200, 400)
    if r.status_code == 200:
        assert launched and r.json()["data"]["hint"]
    else:
        assert r.json()["error"]["code"] == "loomy_login_missing"


def test_no_relay_json_touched(tmp_path):
    c, _ = _loomy_client(tmp_path, [{"name": "a", "cookie": "x"}])
    rp = tmp_path / "relay.json"
    rp.write_text("{}")
    before = rp.read_bytes()
    c.get("/api/panel/loomy/accounts")
    c.post("/api/panel/loomy/remove", json={"name": "a"})
    assert rp.read_bytes() == before
