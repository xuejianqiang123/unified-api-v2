"""旧面板批4 B10/B11 + C1-C4 单测（纯 Python，明文脱敏铁律）。"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI
from starlette.testclient import TestClient

from python_migration.unified_api import prod_config, usage_stats, vault
from python_migration.unified_api.panel.batch4_api import build_batch4_router

_PW = "pw-b4-123"


def _client(tmp_path: Path, *, cred=None):
    (tmp_path / "data").mkdir(exist_ok=True)
    key_path = tmp_path / "data" / ".vaultkey"
    key_path.write_bytes(b"0" * 32)
    if cred is not None:
        cp = tmp_path / "codearts"
        cp.mkdir(exist_ok=True)
        vault.write_file(str(cp / "accounts.json"), json.dumps({"accounts": [cred]}).encode(),
                         key_path=str(key_path))
    cfg = prod_config.ProdConfig(listen="127.0.0.1:8900", api_key="SECRET-KEY-XYZ",
                                 aliases={"a1": {"model": "m"}})
    usage = usage_stats.UsageStats(tmp_path / "data" / "usage.json")
    app = FastAPI()
    app.include_router(build_batch4_router(base=tmp_path, cfg=cfg, usage=usage))
    return TestClient(app, base_url="http://127.0.0.1:8900")


def _cred():
    return {"name": "账号A", "access_key_id": "AK-SECRET-XYZ", "secret_access_key": "SK-SECRET-XYZ",
            "security_token": "STS-XYZ", "refresh_token": "RT-SECRET-XYZ",
            "expires_at": "2099-01-01T00:00:00Z",
            "dpop_private_key_jwk": {"kty": "EC", "d": "DPOP-PRIVATE-XYZ"}}


def test_b10_codearts_accounts_no_secret_leak(tmp_path):
    c = _client(tmp_path, cred=_cred())
    r = c.get("/api/panel/codearts/accounts")
    assert r.status_code == 200
    body = r.text  # 原始响应串扫明文（不仅 json 字段）
    for secret in ("AK-SECRET-XYZ", "SK-SECRET-XYZ", "STS-XYZ", "RT-SECRET-XYZ", "DPOP-PRIVATE-XYZ"):
        assert secret not in body
    acc = r.json()["data"]["accounts"][0]
    assert set(acc) == {"name", "expires_at", "healthy", "needs_refresh", "can_refresh"}
    assert acc["name"] == "账号A" and acc["healthy"] is True and acc["can_refresh"] is True


def test_b10_no_credential_honest_empty(tmp_path):
    c = _client(tmp_path)
    r = c.get("/api/panel/codearts/accounts")
    assert r.status_code == 200 and r.json()["data"]["accounts"] == []


def test_b11_login_honest_503(tmp_path):
    c = _client(tmp_path)
    for method in ("GET", "POST"):
        r = c.request(method, "/api/panel/codearts/login")
        assert r.status_code == 503 and r.json()["error"]["code"] == "login_unavailable"


def test_c1_overview_from_runtime(tmp_path):
    c = _client(tmp_path)
    r = c.get("/api/panel/overview")
    assert r.status_code == 200
    d = r.json()["data"]
    assert "in_flight" in d and "last5m" in d and d["selection_mode"] == "weighted"


def test_c2_logs_from_requests_reader(tmp_path):
    c = _client(tmp_path)
    r = c.get("/api/panel/logs")
    assert r.status_code == 200
    assert isinstance(r.json()["data"], dict)


def test_c3_keys_only_fingerprint(tmp_path):
    c = _client(tmp_path)
    r = c.get("/api/panel/keys")
    assert r.status_code == 200
    d = r.json()["data"]
    assert "SECRET-KEY-XYZ" not in r.text
    assert d["api_key_fp"] and "a1" in d["aliases"]


def test_keys_reveal_returns_full_key_on_demand(tmp_path):
    """用户主动取完整 Key：reveal 端点返回明文；常规 /keys 仍只回指纹。"""
    c = _client(tmp_path)
    r = c.get("/api/panel/keys/reveal")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["api_key"] == "SECRET-KEY-XYZ"
    # 常规端点不受影响：仍不回明文（最小披露基线不变）。
    assert "SECRET-KEY-XYZ" not in c.get("/api/panel/keys").text


def test_c4_task_run_honest_503(tmp_path):
    c = _client(tmp_path)
    r = c.post("/api/panel/tasks/foo/run")
    assert r.status_code == 503 and r.json()["error"]["code"] == "task_unavailable"


def test_no_relay_json_touched(tmp_path):
    c = _client(tmp_path, cred=_cred())
    rp = tmp_path / "data" / "relay.json"
    rp.write_text("{}")
    before = rp.read_bytes()
    c.get("/api/panel/codearts/accounts")
    c.get("/api/panel/overview")
    c.post("/api/panel/tasks/x/run")
    assert rp.read_bytes() == before
