"""GET /api/panel/models 路由层测试（契约 §1.8，v1.5.1）：六字段行形、归一、防镀金。

机械纪律锚点：
- 行形状锁死六字段 {alias,providers[],model,context_length,failover,auto_order}；
- providers 恒数组形（单 provider 归一）；context_length 无键 null（不猜）；
- config 余键（name/model_by_provider 等）**绝不外带**（防镀金）；
- 排序 = config 枚举序（auto_order = i+1）；空配置降级 aliases:[] 不 5xx。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import prod_config, prod_gateway, relay  # noqa: E402
from python_migration.unified_api.panel.gate import build_panel_state  # noqa: E402
from python_migration.unified_api.panel.session import SessionStore  # noqa: E402
from python_migration.unified_api.testkit import ReadOnlyOsFS  # noqa: E402

_PW = "pw-good-123"

_ALIASES = {
    # 枚举序 1：单 provider 字符串 → 归一元数组；无 context_length/failover → null/false
    "glm-5.3": {"provider": "trae", "model": "glm-5.3-real",
                "name": "GLM 5.3", "model_by_provider": {"trae": "glm-5.3-real"}},
    # 枚举序 2：providers 数组（去空去重保序）+ context_length + failover
    "auto": {"providers": ["relay", "trae", "relay", ""], "model": "up-auto",
             "context_length": 200000, "failover": True, "name": "Auto"},
    # 枚举序 3：缺 model（空串同 Go 零值）、ctx 非数值 → null
    "bare": {"providers": ["relay"], "context_length": "big", "failover": "yes"},
}


class ReadOnlyFsMem:
    def exists(self, path): return False
    def read_bytes(self, path): return b"{}"


def _make(tmp_path, aliases=_ALIASES):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test-key",
        "aliases": aliases,
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"}},
        "panel": {"enabled": True, "auth": "admin:" + _PW},
    }).encode()
    cfg = prod_config.load_prod_config(raw)
    client = relay.Client(relay.Pool(relay.Options(state_file=""),
                                     clock=FakeClock(), state={"endpoints": []}))
    state = build_panel_state(cfg, base=tmp_path,
                              store=SessionStore(now=lambda: 1_000_000.0))
    app = prod_gateway.build_prod_app(cfg, client, ReadOnlyFsMem(), panel_state=state)
    return TestClient(app, base_url="http://127.0.0.1:8900")


def _login(c: TestClient):
    return c.post("/api/panel/login", json={"username": "admin", "password": _PW})


def test_unauthenticated_401(tmp_path):
    c = _make(tmp_path)
    r = c.get("/api/panel/models")
    assert r.status_code == 401 and r.json()["error"]["code"] == "panel_unauthorized"


def test_bearer_without_cookie_not_accepted(tmp_path):
    # §1.6 互不串：/api/panel/* 只认 cookie；与 /v1/models（Bearer 门禁）互不混用。
    c = _make(tmp_path)
    r = c.get("/api/panel/models", headers={"Authorization": "Bearer sk-test-key"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "panel_unauthorized"


def test_row_shape_six_keys_and_order(tmp_path):
    c = _make(tmp_path)
    assert _login(c).status_code == 200
    r = c.get("/api/panel/models")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    rows, total = d["data"]["aliases"], d["data"]["total"]
    assert total == len(rows) == 3
    assert [x["alias"] for x in rows] == ["glm-5.3", "auto", "bare"]  # config 枚举序
    assert [x["auto_order"] for x in rows] == [1, 2, 3]
    for row in rows:
        assert set(row) == {"alias", "providers", "model", "context_length",
                            "failover", "auto_order"}  # 六字段锁死


def test_normalization_no_gilding(tmp_path):
    c = _make(tmp_path)
    assert _login(c).status_code == 200
    rows = c.get("/api/panel/models").json()["data"]["aliases"]
    g, a, b = rows
    assert g["providers"] == ["trae"]  # 单 provider 归一元数组
    assert g["model"] == "glm-5.3-real"
    assert g["context_length"] is None and g["failover"] is False  # 无键不猜
    assert a["providers"] == ["relay", "trae"]  # 去空去重保序
    assert a["context_length"] == 200000 and a["failover"] is True
    assert b["model"] == ""  # 缺 model 同 Go 零值空串
    assert b["context_length"] is None  # 非数值 → null 不猜
    assert b["failover"] is False  # 非 bool → false
    for row in rows:  # 防镀金：name/model_by_provider/provider 单数形绝不外带
        assert "name" not in row and "model_by_provider" not in row and "provider" not in row


def test_empty_aliases_degrade(tmp_path):
    c = _make(tmp_path, aliases={})
    assert _login(c).status_code == 200
    r = c.get("/api/panel/models")
    assert r.status_code == 200
    assert r.json()["data"] == {"aliases": [], "total": 0}  # 空配置不 5xx


def test_missing_aliases_key_degrade(tmp_path):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test-key",
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"}},
        "panel": {"enabled": True, "auth": "admin:" + _PW},
    }).encode()
    cfg = prod_config.load_prod_config(raw)
    client = relay.Client(relay.Pool(relay.Options(state_file=""),
                                     clock=FakeClock(), state={"endpoints": []}))
    state = build_panel_state(cfg, base=tmp_path,
                              store=SessionStore(now=lambda: 1_000_000.0))
    app = prod_gateway.build_prod_app(cfg, client, ReadOnlyFsMem(), panel_state=state)
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    assert _login(c).status_code == 200
    r = c.get("/api/panel/models")
    assert r.status_code == 200
    assert r.json()["data"] == {"aliases": [], "total": 0}
