"""旧面板批1 B2 workbuddy 删除单测（三步删除：.trash 备份+原文件删+池剔除落盘）。"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import FastAPI
from starlette.testclient import TestClient

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import auth, pool, session_router
from python_migration.unified_api.account_source import AccountSource
from python_migration.unified_api.osfs import OsFS
from python_migration.unified_api.panel.wb_remove import build_wb_remove_router

_U1 = "u-to-delete"


def _setup(tmp_path: Path):
    auths = tmp_path / "auths"
    auths.mkdir(exist_ok=True)
    import time
    doc = {"auth": {"accessToken": "ACCESS-SECRET-123", "refreshToken": "REFRESH-SECRET-456",
                    "expiresAt": int(time.time()) + 3600, "domain": "www.codebuddy.cn", "realm": "cn"},
           "account": {"uid": _U1, "nickname": "待删号"}}
    f = auths / f"workbuddy-{_U1}.json"
    f.write_text(json.dumps(doc))
    a = auth.parse(f.read_bytes())
    a.file_path = str(f)
    auths_by_uid = {_U1: a}
    clock = FakeClock()
    p = pool.Pool(clock=clock, fs=OsFS(), state_fp=str(tmp_path / "data" / "state.json"))
    (tmp_path / "data").mkdir(exist_ok=True)
    p.add(_U1, "cn", None, "待删号")
    p.dirty = True
    r = session_router.Router(clock=lambda: __import__("datetime").datetime.now(),
                              uid_source=lambda: p.available_uids())
    src = AccountSource(p, auths_by_uid, r)
    return src, f, p


def _client(src):
    app = FastAPI()
    app.include_router(build_wb_remove_router(account_source=src))
    return TestClient(app, base_url="http://127.0.0.1:8900")


def test_three_step_delete_all_present(tmp_path):
    src, f, p = _setup(tmp_path)
    assert f.exists()
    r = _client(src).post("/api/panel/workbuddy/remove", json={"uid": _U1})
    assert r.status_code == 200 and r.json()["data"]["removed"] == _U1
    # ① .trash 备份含 refresh token（不直接删）
    backup = tmp_path / "auths" / ".trash" / f.name
    assert backup.exists() and b"REFRESH-SECRET-456" in backup.read_bytes()
    # ② 原文件删
    assert not f.exists()
    # ③ 池剔除 + state.json 落盘（重启不复活）
    assert _U1 not in p.by_uid and _U1 not in src._auths
    state = json.loads((tmp_path / "data" / "state.json").read_text())
    assert _U1 not in state.get("accounts", {})


def test_uid_traversal_and_empty_400(tmp_path):
    src, _, _ = _setup(tmp_path)
    c = _client(src)
    for uid in ("", "../evil", "a/b", "a\\b", "..", "a..b"):
        r = c.post("/api/panel/workbuddy/remove", json={"uid": uid})
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"


def test_unknown_uid_404_no_filename_guess(tmp_path):
    src, f, _ = _setup(tmp_path)
    r = _client(src).post("/api/panel/workbuddy/remove", json={"uid": "not-exist"})
    assert r.status_code == 404 and f.exists()  # 不猜文件名、不误删


def test_bad_json_400(tmp_path):
    src, _, _ = _setup(tmp_path)
    r = _client(src).post("/api/panel/workbuddy/remove", content=b"not json")
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_json"


def test_no_secret_in_log_and_no_relay(tmp_path, caplog):
    src, f, _ = _setup(tmp_path)
    rp = tmp_path / "data" / "relay.json"
    rp.write_text("{}")
    before = rp.read_bytes()
    with caplog.at_level(logging.INFO):
        _client(src).post("/api/panel/workbuddy/remove", json={"uid": _U1})
    assert "ACCESS-SECRET-123" not in caplog.text and "REFRESH-SECRET-456" not in caplog.text
    assert rp.read_bytes() == before
