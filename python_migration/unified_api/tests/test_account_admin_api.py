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


def test_no_relay_json_touched(tmp_path):
    c, _, _ = _setup(tmp_path)  # _setup 先建 data/ 再写 relay.json
    rp = tmp_path / "data" / "relay.json"
    rp.write_text("{}")
    before = rp.read_bytes()
    c.post("/api/panel/accounts/order", json={"provider": "workbuddy", "names": ["u2", "u1"]})
    c.post("/api/panel/accounts/workbuddy/u1/toggle", json={"disabled": True})
    c.get("/api/panel/quota")
    assert rp.read_bytes() == before
