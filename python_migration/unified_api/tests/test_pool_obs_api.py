"""旧面板批2 B6-B9 单测：号池状态/模式写口/活动/用量读面（纯 Python）。"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI
from starlette.testclient import TestClient

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import pool, session_router, usage_stats
from python_migration.unified_api.account_source import AccountSource
from python_migration.unified_api.osfs import OsFS
from python_migration.unified_api.panel.pool_obs_api import build_pool_obs_router


def _setup(tmp_path: Path, *, usage=None):
    (tmp_path / "data").mkdir(exist_ok=True)
    clock = FakeClock()
    p = pool.Pool(clock=clock, fs=OsFS(), state_fp=str(tmp_path / "data" / "state.json"))
    p.add("u1", "cn")
    r = session_router.Router(clock=lambda: datetime.now(timezone.utc),
                              uid_source=lambda: p.available_uids())
    src = AccountSource(p, {}, r)
    app = FastAPI()
    app.include_router(build_pool_obs_router(account_source=src, base=tmp_path, usage=usage))
    return TestClient(app, base_url="http://127.0.0.1:8900"), p, src


def test_pool_status_real_counts(tmp_path):
    c, _, _ = _setup(tmp_path)
    r = c.get("/api/panel/pool")
    assert r.status_code == 200 and r.json()["data"]["total"] == 1
    assert "selection_mode" in r.json()["data"]


def test_pool_mode_write_memory_only(tmp_path):
    c, p, _ = _setup(tmp_path)
    assert p.selection_mode() == "weighted"
    r = c.post("/api/panel/pool/mode", json={"mode": "priority"})
    assert r.status_code == 200 and r.json()["data"]["mode"] == "priority"
    assert p.selection_mode() == "priority"
    assert c.get("/api/panel/pool").json()["data"]["selection_mode"] == "priority"
    # 不写 config/relay.json：data 下无新增配置
    assert not (tmp_path / "data" / "relay.json").exists()


def test_pool_mode_validation(tmp_path):
    c, _, _ = _setup(tmp_path)
    for body in ({"mode": "bad"}, {}, "not dict"):
        r = c.post("/api/panel/pool/mode", json=body)
        assert r.status_code == 400 and r.json()["error"]["code"] in ("bad_request", "bad_json")


def test_activity_honest_empty(tmp_path):
    c, _, _ = _setup(tmp_path)
    r = c.get("/api/panel/activity")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["requests"] == 0 and d["ok"] == 0 and isinstance(d["by_provider"], dict)


def test_usage_from_injected_book(tmp_path):
    book = usage_stats.UsageStats(tmp_path / "data" / "usage.json")
    book.add_req()
    book.add_tokens(123)
    c, _, _ = _setup(tmp_path, usage=book)
    r = c.get("/api/panel/usage")
    d = r.json()["data"]
    assert r.status_code == 200 and d["today_req"] == 1 and d["today_tokens"] == 123


def test_usage_honest_empty_when_unwired(tmp_path):
    c, _, _ = _setup(tmp_path, usage=None)
    r = c.get("/api/panel/usage")
    assert r.status_code == 200 and r.json()["data"]["accounts"] == []


def test_no_relay_json_touched(tmp_path):
    c, _, _ = _setup(tmp_path)
    c.post("/api/panel/pool/mode", json={"mode": "priority"})
    c.get("/api/panel/activity")
    assert not (tmp_path / "data" / "relay.json").exists()
