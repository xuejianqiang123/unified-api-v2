"""旧面板批6 签到类单测（红线裁定：本批不触发任何真实签到写，全 FakeTransport/注入）。"""
from __future__ import annotations

import base64
import json
from pathlib import Path

from fastapi import FastAPI
from starlette.testclient import TestClient

from python_migration.unified_api import relay
from python_migration.unified_api.panel.checkin_api import (
    build_checkin_router, checkin_history_payload)


def _client(tmp_path: Path, *, trae_admin=None, trae_enabled=True, fn=None):
    (tmp_path / "data").mkdir(exist_ok=True)
    app = FastAPI()
    app.include_router(build_checkin_router(
        base=tmp_path, trae_admin=trae_admin, trae_enabled=trae_enabled,
        codearts_checkin_fn=fn))
    return TestClient(app, base_url="http://127.0.0.1:8900")


def test_c5_readonly_from_checkin_json(tmp_path):
    rec = {"started_at": "2026-12-03T01:00:00Z", "finished_at": "2026-12-03T01:01:00Z",
           "total": 4, "ok": 2, "already": 1, "fail": 0, "skipped": 1,
           "results": [{"uid": "u1", "status": "ok"}]}
    c = _client(tmp_path)  # _client 先建 data/ 再写 checkin.json
    (tmp_path / "data" / "checkin.json").write_text(
        json.dumps({"version": 1, "records": [rec]}), encoding="utf-8")
    r = c.get("/api/panel/checkin")
    assert r.status_code == 200
    ck = r.json()["data"]["workbuddy"]["checkins"]
    assert ck == [rec]
    assert r.json()["data"]["doubao"]["enabled"] is False  # 不造启用状态


def test_c5_honest_empty_no_file(tmp_path):
    c = _client(tmp_path)
    r = c.get("/api/panel/checkin")
    assert r.status_code == 200 and r.json()["data"]["workbuddy"]["checkins"] == []


def test_a9_trae_checkin_forward_via_fake(tmp_path):
    tr = relay.FakeTransport([relay.Response(200, b'{"success":true,"checked_in":true}')])
    def admin(method, path, payload):
        from python_migration.unified_api.relay import Request
        resp = tr.send(Request(url="http://trae" + path, method=method, headers={}, body=payload))
        return int(resp.status), resp.body
    c = _client(tmp_path, trae_admin=admin)
    r = c.post("/api/panel/trae/checkin/acc-1")
    assert r.status_code == 200 and r.json()["checked_in"] is True
    req = tr.calls[0]
    assert req["method"] == "POST" and req["url"] == "http://trae/api/checkin/account/acc-1"
    assert base64.b64decode(req["body_b64"]) == b""  # 无 body


def test_a9_trae_disabled_503_and_invalid_id(tmp_path):
    c = _client(tmp_path, trae_enabled=False)
    assert c.post("/api/panel/trae/checkin/a1").status_code == 503
    c2 = _client(tmp_path, trae_admin=lambda *a: (200, b"{}"))
    for bad in ("../evil", "a/b", "x" * 129):
        assert c2.post(f"/api/panel/trae/checkin/{bad}").status_code in (400, 404)


def test_b12_codearts_checkin_honest_503_and_injected_protocol(tmp_path):
    c = _client(tmp_path)  # 生产不注入
    r = c.post("/api/panel/codearts/checkin")
    assert r.status_code == 503 and r.json()["error"]["code"] == "checkin_unavailable"
    assert "真实客户端/IDE" in r.json()["error"]["message"]
    # 注入缝协议单测（验 payload=provider 名，生产不注入）
    got = []
    c2 = _client(tmp_path, fn=lambda provider: got.append(provider) or {"ok": True})
    r2 = c2.post("/api/panel/codearts/checkin")
    assert r2.status_code == 200 and r2.json()["data"] == {"ok": True}
    assert got == ["codearts"]


def test_c6_gateway_checkin_honest_503_no_write(tmp_path):
    c = _client(tmp_path)
    r = c.post("/api/panel/checkin", json={"all": True})
    assert r.status_code == 503 and r.json()["error"]["code"] == "checkin_unavailable"
    assert "710010702" in r.json()["error"]["message"]


def test_no_relay_json_touched_no_real_write(tmp_path):
    c = _client(tmp_path)
    rp = tmp_path / "data" / "relay.json"
    rp.write_text("{}")
    before = rp.read_bytes()
    c.get("/api/panel/checkin")
    c.post("/api/panel/codearts/checkin")
    c.post("/api/panel/checkin", json={})
    assert rp.read_bytes() == before
    assert not (tmp_path / "data" / "checkin.json").exists()  # 本批未写签到流水


# ---- L3 GET /v1/checkin/history 只读回放（Go checkin_history.go 同形）----

def test_history_payload_full_contract_and_no_write(tmp_path):
    (tmp_path / "data").mkdir(exist_ok=True)
    rec = {"started_at": "2026-12-03T01:00:00Z", "finished_at": "2026-12-03T01:01:00Z",
           "total": 3, "ok": 2, "already": 1, "fail": 0, "skipped": 0,
           "results": [{"uid": "u1", "nickname": "n", "realm": "cn",
                        "status": "ok", "credits": 10}]}
    (tmp_path / "data" / "checkin.json").write_text(
        json.dumps({"version": 1, "records": [rec]}), encoding="utf-8")
    rp = tmp_path / "data" / "relay.json"
    rp.write_text("{}")
    before = rp.read_bytes()

    p = checkin_history_payload(base=tmp_path, now_fn=lambda: 1_700_000_000.0)
    # Go CheckinHistoryResponse 顶层字段逐字对齐
    assert set(p) == {"server_now", "tz", "tz_offset_seconds", "today",
                      "enabled", "hours", "jitter_minutes", "records"}
    assert p["records"] == [rec]  # records 原样回放，result 字段不改形态
    assert p["enabled"] is False and p["hours"] == [] and p["jitter_minutes"] == 0
    assert "next_fire_at" not in p  # 调度器未装配 → omitempty
    assert p["today"] and p["server_now"] and isinstance(p["tz_offset_seconds"], int)
    assert rp.read_bytes() == before  # 只读：不碰 relay.json
    assert (tmp_path / "data" / "checkin.json").read_bytes()  # 原文件仍在、未重写


def test_history_payload_honest_empty_no_file(tmp_path):
    p = checkin_history_payload(base=tmp_path)
    assert p["records"] == [] and p["enabled"] is False


def test_history_payload_injected_schedule(tmp_path):
    class Sched:
        def checkin_schedule(self):
            return True, [9, 21], 15
        def next_checkin_at(self, now):
            class T:
                def is_zero(self): return False
                def isoformat(self): return "2026-12-04T09:15:00+08:00"
            return T()
    p = checkin_history_payload(base=tmp_path, schedule=Sched())
    assert p["enabled"] is True and p["hours"] == [9, 21] and p["jitter_minutes"] == 15
    assert p["next_fire_at"] == "2026-12-04T09:15:00+08:00"
