"""步骤 2 判据：顶班脚本（scripts/wb2a_compensation/wb2a_compensate.py）回写签到流水。

对拍基准：计划「步骤 2 顶班脚本回写流水（A 落地）」——
- workbuddy 批 → CheckinRecord（data/checkin.json）；
- 豆包逐号 → checkinResult 行（data/usage_checkin.jsonl）；
- `checkin_history_payload` 能解析出该批；豆包行 status/message 与日志文案一致。

🔴 失效点注入：把 workbuddy 批误落 usage_checkin.jsonl → 断言红（test_workbuddy_batch_not_in_doubao_log）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]  # .../unified-api-v2
SCHED_DIR = REPO / "python_migration" / "unified_api" / "scheduler"
if str(SCHED_DIR) not in sys.path:
    sys.path.insert(0, str(SCHED_DIR))

# 先载入共享写者为顶层模块，供 wb2a_compensate 的 `from checkin_history import ...` 复用同一实例。
import checkin_history  # noqa: E402  (top-level)

from python_migration.unified_api.panel.checkin_api import (  # noqa: E402
    checkin_history_payload,
)


def _load_wb2a():
    path = REPO / "scripts" / "wb2a_compensation" / "wb2a_compensate.py"
    spec = importlib.util.spec_from_file_location("wb2a_compensate", str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["wb2a_compensate"] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeTransport:
    """http_post 假桩：按 URL 前缀路由到固定响应，绝不打真实网络。"""

    def __init__(self):
        self.calls = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append(url)
        if "daily-checkin" in url:
            return 200, json.dumps({"code": 0, "msg": ""}).encode("utf-8")
        if "get-user-resource" in url:
            return 200, json.dumps({"code": 0, "data": {"Response": {"Data": {
                "Accounts": [{"CapacityRemain": 1453}]}}}}).encode("utf-8")
        if "/alice/ug/campaign/v3/detail" in url:   # DOUBAO_DETAIL_PATH 实际形态
            return 200, json.dumps({"data": {"tasks": [{"campaign_code": "daily_signin",
                                                        "daily_checkin": {
                                                            "checked_in_today": False,
                                                            "continuous_days": 3,
                                                            "reward": {"reward_amount": 100}}}]}}).encode("utf-8")
        if url.rstrip("/").endswith("/checkin"):
            return 200, json.dumps({"status": 0,
                                    "data": {"checked_in": True, "continuous_days": 3,
                                             "reward_amount": 100}}).encode("utf-8")
        return 404, b"{}"


@pytest.fixture()
def wb2a(tmp_path, monkeypatch):
    mod = _load_wb2a()

    auths = tmp_path / "auths"
    auths.mkdir()
    (auths / "workbuddy-test.json").write_text(json.dumps({
        "account": {"uid": "2c4fd65c-d662-4d34-a395-7a64b8a3ca52", "nickname": "岁岁平安"},
        "auth": {"accessToken": "tok", "refreshToken": "ref", "domain": "cn",
                 "realm": "cn", "expiresAt": 0},
    }), encoding="utf-8")

    doubao = tmp_path / "doubao"
    doubao.mkdir()
    doubao_accounts = doubao / "accounts.json"
    doubao_accounts.write_text(json.dumps({"accounts": [
        {"name": "web-7f70686f", "cookie": "msToken=abc; sessionid=s1", "device_id": "d1"}]}),
        encoding="utf-8")

    data = tmp_path / "data"
    data.mkdir()

    for k, v in {
        "WB2A_COMP_AUTHS_DIR": str(auths),
        "WB2A_COMP_DOUBAO_ACCOUNTS": str(doubao_accounts),
        "WB2A_COMP_STATE_FILE": str(data / "state.json"),
        "WB2A_COMP_LOG_DIR": str(tmp_path / "logs"),
        "WB2A_COMP_STATE_DIR": str(tmp_path / "state"),
        "WB2A_COMP_CHECKIN_LEDGER": str(data / "checkin.json"),
        "WB2A_COMP_DOUBAO_LEDGER": str(data / "usage_checkin.jsonl"),
    }.items():
        monkeypatch.setenv(k, v)

    transport = _FakeTransport()
    monkeypatch.setattr(mod, "http_post", transport)
    return mod, transport, tmp_path


def _args(dry_run=False):
    return types.SimpleNamespace(dry_run=dry_run, only=None)


def test_wb2a_run_writes_both_ledgers(wb2a):
    mod, transport, tmp = wb2a
    cfg = mod.Config()
    log = mod.Logger(cfg.log_dir)
    gate = mod.DayGate(cfg.state_dir, log)

    rc = mod.run_checkin_workbuddy(cfg, log, gate, _args(dry_run=False))
    assert rc == 0
    rc = mod.run_checkin_doubao(cfg, log, gate, _args(dry_run=False))
    assert rc == 0

    data = tmp / "data"

    # 1) workbuddy 批 → checkin.json
    doc = json.loads((data / "checkin.json").read_text(encoding="utf-8"))
    assert doc["version"] == 1
    assert len(doc["records"]) == 1
    rec = doc["records"][0]
    assert rec["total"] == 1 and rec["ok"] == 1
    assert rec["results"][0]["uid"].startswith("2c4fd65c")
    assert rec["results"][0]["credits"] == 1453

    # 2) 豆包逐号 → usage_checkin.jsonl
    rows = [json.loads(x) for x in (data / "usage_checkin.jsonl").read_text(encoding="utf-8").splitlines() if x]
    assert rows, "doubao ledger 空"
    r = rows[0]
    assert r["name"] == "web-7f70686f"
    assert r["status"] in ("ok", "already", "error", "no_campaign")
    assert "checked_in" in r["message"] or "签到" in r["message"] or "reward" in r["message"]

    # 3) checkin_history_payload 能解析该批（base=repo 根，内部拼 data/checkin.json）
    payload = checkin_history_payload(base=tmp, schedule=None)
    assert isinstance(payload, dict) and "records" in payload
    assert len(payload["records"]) == 1


def test_doubao_row_message_matches_log_text(wb2a):
    """豆包行 status/message 与红线文案一致（710010702 拒签场景）。"""
    mod, transport, tmp = wb2a
    cfg = mod.Config()
    log = mod.Logger(cfg.log_dir)
    gate = mod.DayGate(cfg.state_dir, log)

    # 强制 sidecar 拒签 710010702
    def _reject(url, headers, body, timeout):
        if url.rstrip("/").endswith("/checkin"):
            return 200, json.dumps({"error": "710010702 服务端拒绝"}).encode("utf-8")
        return transport(url, headers, body, timeout)

    mod.http_post = _reject
    mod.run_checkin_doubao(cfg, log, gate, _args(dry_run=False))

    rows = [json.loads(x) for x in (tmp / "data" / "usage_checkin.jsonl").read_text(encoding="utf-8").splitlines() if x]
    assert rows, "doubao ledger 空"
    r = rows[0]
    assert r["status"] == "error"
    assert "710010702" in r["message"]


def test_workbuddy_batch_not_in_doubao_log(wb2a):
    """🔴 失效点注入：workbuddy 批不得落 usage_checkin.jsonl。"""
    mod, transport, tmp = wb2a
    cfg = mod.Config()
    log = mod.Logger(cfg.log_dir)
    gate = mod.DayGate(cfg.state_dir, log)

    # 只跑 workbuddy（doubao 侧不执行）
    mod.run_checkin_workbuddy(cfg, log, gate, _args(dry_run=False))

    log_path = tmp / "data" / "usage_checkin.jsonl"
    if log_path.exists():
        rows = [json.loads(x) for x in log_path.read_text(encoding="utf-8").splitlines() if x]
        assert all("2c4fd65c" not in json.dumps(r) for r in rows), \
            "workbuddy 批被误写入 usage_checkin.jsonl"
    # 反向：checkin.json 确实有该批
    doc = json.loads((tmp / "data" / "checkin.json").read_text(encoding="utf-8"))
    assert doc["records"] and doc["records"][0]["results"][0]["uid"].startswith("2c4fd65c")
