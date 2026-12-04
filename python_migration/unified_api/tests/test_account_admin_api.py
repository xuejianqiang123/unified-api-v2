"""旧面板批2 B3/B4/B5 单测：账号排序/启停/额度读面（纯 Python）。"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI
from starlette.testclient import TestClient

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import pool, session_router
from python_migration.unified_api.account_source import AccountSource
from python_migration.unified_api.osfs import OsFS
from python_migration.unified_api.panel.account_admin_api import build_account_admin_router


def _setup(tmp_path: Path, uids=("u1", "u2")):
    (tmp_path / "data").mkdir(exist_ok=True)
    clock = FakeClock()
    p = pool.Pool(clock=clock, fs=OsFS(), state_fp=str(tmp_path / "data" / "state.json"))
    for u in uids:
        p.add(u, "cn")
    p.dirty = True
    r = session_router.Router(clock=lambda: __import__("datetime").datetime.now(),
                              uid_source=lambda: p.available_uids())
    src = AccountSource(p, {}, r)
    app = FastAPI()
    app.include_router(build_account_admin_router(account_source=src, base=tmp_path))
    return TestClient(app, base_url="http://127.0.0.1:8900"), p, src


def test_order_full_list_success_and_persist(tmp_path):
    c, p, _ = _setup(tmp_path)
    r = c.post("/api/panel/accounts/order", json={"provider": "workbuddy", "names": ["u2", "u1"]})
    assert r.status_code == 200 and r.json()["data"]["names"] == ["u2", "u1"]
    assert p.by_uid["u2"].priority == 1 and p.by_uid["u1"].priority == 2
    state = json.loads((tmp_path / "data" / "state.json").read_text())
    assert state["accounts"]["u2"]["priority"] == 1


def test_order_rejects_partial_or_duplicate(tmp_path):
    c, _, _ = _setup(tmp_path)
    for names in (["u1"], ["u1", "u1"], ["u1", "u2", "u3"]):
        r = c.post("/api/panel/accounts/order", json={"provider": "workbuddy", "names": names})
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"


def test_order_unwired_provider_503(tmp_path):
    c, _, _ = _setup(tmp_path)
    r = c.post("/api/panel/accounts/order", json={"provider": "doubao", "names": ["u1", "u2"]})
    assert r.status_code == 503 and r.json()["error"]["code"] == "provider_unavailable"


def test_toggle_workbuddy_success_and_persist(tmp_path):
    c, p, _ = _setup(tmp_path)
    r = c.post("/api/panel/accounts/workbuddy/u1/toggle", json={"disabled": True})
    assert r.status_code == 200 and r.json()["data"]["disabled"] is True
    assert p.manual_disabled_state("u1")[0] is True
    state = json.loads((tmp_path / "data" / "state.json").read_text())
    assert state["accounts"]["u1"]["manual_disabled"] is True


def test_toggle_validation_404_and_unwired(tmp_path):
    c, _, _ = _setup(tmp_path)
    assert c.post("/api/panel/accounts/workbuddy/u1/toggle", json={"disabled": "yes"}).status_code == 400
    assert c.post("/api/panel/accounts/workbuddy/nope/toggle", json={"disabled": True}).status_code == 404
    assert c.post("/api/panel/accounts/doubao/u1/toggle", json={"disabled": True}).status_code == 503


def test_quota_honest_empty_when_no_provider_data(tmp_path):
    c, _, _ = _setup(tmp_path)
    r = c.get("/api/panel/quota")
    assert r.status_code == 200 and r.json()["data"]["accounts"] == []


def _setup_quota(tmp_path, quota_client):
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "doubao2api").mkdir(exist_ok=True)
    (tmp_path / "doubao2api" / "accounts.json").write_text(json.dumps({"accounts": [
        {"name": "web-7f70686f", "cookie": "sessionid=SECRET"},
        {"name": "local-225d1f7a", "cookie": "sessionid=SECRET2"},
    ]}))
    app = FastAPI()
    app.include_router(build_account_admin_router(
        account_source=None, base=tmp_path, quota_client=quota_client))
    return TestClient(app, base_url="http://127.0.0.1:8900")


def test_quota_wired_real_doubao_values(tmp_path):
    class _Q:
        def query(self, acc):
            return {"account": acc["name"], "total": 5400.0, "used": 0.0,
                    "remaining": 5400.0, "groups": []} if acc["name"].startswith("web") else {
                "account": acc["name"], "total": 2100.0, "used": 31.0,
                "remaining": 2069.0, "groups": []}

    c = _setup_quota(tmp_path, _Q())
    r = c.get("/api/panel/quota")
    assert r.status_code == 200
    got = {a["name"]: a for a in r.json()["data"]["accounts"]}
    assert got["web-7f70686f"]["remaining"] == 5400.0
    assert got["web-7f70686f"]["total"] == 5400.0
    assert got["local-225d1f7a"]["remaining"] == 2069.0


def test_quota_error_passthrough_no_fake_zero(tmp_path):
    class _Q:
        def query(self, acc):
            return {"account": acc["name"], "total": 0.0, "used": 0.0,
                    "remaining": 0.0, "error": "登录已过期 710012001"}

    c = _setup_quota(tmp_path, _Q())
    r = c.get("/api/panel/quota")
    assert r.status_code == 200
    for a in r.json()["data"]["accounts"]:
        assert "710012001" in a.get("error", "")


def test_quota_extra_fn_loomy_codearts_workbuddy(tmp_path):
    """Go 回归：Loomy/CodeArts/WorkBuddy 额度由注入查询器返回，带 provider 供前端区分。"""
    (tmp_path / "data").mkdir(exist_ok=True)
    def _extra():
        return {
            "loomy": [{"name": "local", "remaining": 5400, "total": 100}],
            "codearts": [{"name": "hw01", "remaining": 4600, "credits_expiring": 500}],
            "workbuddy": [{"name": "u1", "remaining": 3298.74}],
        }
    app = FastAPI()
    app.include_router(build_account_admin_router(
        account_source=None, base=tmp_path, extra_quota_fn=_extra))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    r = c.get("/api/panel/quota")
    assert r.status_code == 200
    got = {(a["provider"], a["name"]): a for a in r.json()["data"]["accounts"]
           if a.get("provider")}
    assert got[("loomy", "local")]["remaining"] == 5400
    assert got[("codearts", "hw01")]["credits_expiring"] == 500
    assert got[("workbuddy", "u1")]["remaining"] == 3298.74


def test_quota_extra_fn_error_passthrough(tmp_path):
    (tmp_path / "data").mkdir(exist_ok=True)
    def _extra():
        return {"codearts": [{"name": "hw01", "error": "额度查询 HTTP 401: denied"}]}
    app = FastAPI()
    app.include_router(build_account_admin_router(
        account_source=None, base=tmp_path, extra_quota_fn=_extra))
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    r = c.get("/api/panel/quota")
    ca = [a for a in r.json()["data"]["accounts"] if a.get("provider") == "codearts"]
    assert len(ca) == 1 and "401" in ca[0]["error"]


def test_no_relay_json_touched(tmp_path):
    c, _, _ = _setup(tmp_path)  # _setup 先建 data/ 再写 relay.json
    rp = tmp_path / "data" / "relay.json"
    rp.write_text("{}")
    before = rp.read_bytes()
    c.post("/api/panel/accounts/order", json={"provider": "workbuddy", "names": ["u2", "u1"]})
    c.post("/api/panel/accounts/workbuddy/u1/toggle", json={"disabled": True})
    c.get("/api/panel/quota")
    assert rp.read_bytes() == before
