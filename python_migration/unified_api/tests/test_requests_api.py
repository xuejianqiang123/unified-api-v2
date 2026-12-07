"""GET /api/panel/requests 路由层测试（契约 v1.4 §4.2）：鉴权、参数校验矩阵、信封、降级。

机械纪律锚点：
- **绝不读 data/admin_audit.log**（铁律 :360）——本文件以 spy Path.open + 哨兵内容
  双保险机械断言：任何对 admin_audit.log 的 open 直接 AssertionError；
- 参数校验失败统一 400 invalid_request（§1.2），成功信封 {"ok":true,"data":{...}}；
- 缺失 activity.jsonl 降级空载荷 200，不 5xx（:362-363）。
"""
from __future__ import annotations

import json
import pathlib
from urllib.parse import urlencode

from starlette.testclient import TestClient

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import relay
from python_migration.unified_api.panel.gate import build_panel_state
from python_migration.unified_api.panel.session import SessionStore
from python_migration.unified_api.prod_config import ProdConfig
from python_migration.unified_api.prod_gateway import build_prod_app
from python_migration.unified_api.testkit import ReadOnlyOsFS

_PW = "pw-good-123"
_SENTINEL = "SENTINEL-AUDIT-8f2e"


class FakeNow:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _row(at="2026-11-30T10:00:00+08:00", provider="relay", model="m1", alias="a1",
         status=200, ms=100, stream=False, tokens=10, **extra) -> dict:
    d = {"at": at, "provider": provider, "model": model, "alias": alias,
         "status": status, "ms": ms, "stream": stream, "tokens": tokens}
    d.update(extra)
    return d


def _make_app(tmp_path, *, clock=None) -> TestClient:
    cfg = ProdConfig(listen="127.0.0.1:8900", api_key="test-api-key",
                     panel={"enabled": True, "auth": "admin:" + _PW})
    client = relay.Client(relay.Pool(relay.Options(state_file=""),
                                     clock=FakeClock(), state={"endpoints": []}))
    state = build_panel_state(
        cfg, base=tmp_path, now=clock,
        # 显式旧口径 TTL（与 test_panel_routes 同款：机制锁与长期默认值解耦）
        store=SessionStore(now=clock, idle_s=7200.0, absolute_s=86400.0)
        if clock is not None else None)
    app = build_prod_app(cfg, client, ReadOnlyOsFS(base=None), panel_state=state)
    return TestClient(app, base_url="http://127.0.0.1:8900")


def _seed(tmp_path, rows: list) -> None:
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "activity.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8")


def _login(c: TestClient):
    return c.post("/api/panel/login", json={"username": "admin", "password": _PW})


def _get(c: TestClient, **qp):
    return c.get("/api/panel/requests?" + urlencode(qp) if qp
                 else "/api/panel/requests")


# ---- 鉴权（withAuth 分支 5：/api/panel/* 只认 cookie）----

def test_unauthenticated_401(tmp_path):
    c = _make_app(tmp_path)
    r = c.get("/api/panel/requests")
    assert r.status_code == 401 and r.json()["error"]["code"] == "panel_unauthorized"


# ---- 信封与载荷形状（:349-358）----

def test_envelope_and_summary_shape(tmp_path):
    _seed(tmp_path, [_row(), _row(model="m2", status=500)])
    c = _make_app(tmp_path)
    assert _login(c).status_code == 200
    r = _get(c)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    data = body["data"]
    assert set(data) == {"items", "total", "page", "limit", "hasMore", "summary"}
    assert data["total"] == 2 and data["page"] == 1 and data["limit"] == 50
    assert data["hasMore"] is False and len(data["items"]) == 2
    s = data["summary"]
    assert set(s) == {"window", "models"}
    assert s["window"] == {"count": 2, "capacity": 500}
    assert {m["model"] for m in s["models"]} == {"m1", "m2"}
    # 行对象原样透传：九核心键不重命名、不补 model_name
    it = data["items"][0]
    assert "model_name" not in it and it["model"] in ("m1", "m2")


def test_pagination_params_roundtrip(tmp_path):
    _seed(tmp_path, [_row(at=f"2026-11-30T10:00:{i:02d}+08:00", model=f"m{i}")
                     for i in range(5)])
    c = _make_app(tmp_path)
    _login(c)
    r = _get(c, page=2, limit=2, sort="asc")
    d = r.json()["data"]
    assert [i["model"] for i in d["items"]] == ["m2", "m3"]
    assert d["total"] == 5 and d["hasMore"] is True


def test_filter_q_case_insensitive_via_api(tmp_path):
    _seed(tmp_path, [_row(model="DeepSeek-Chat", alias="prod-A"),
                     _row(model="gpt-4o", alias="prod-B")])
    c = _make_app(tmp_path)
    _login(c)
    assert _get(c, q="deepseek").json()["data"]["total"] == 1
    assert _get(c, model="GPT-4O").json()["data"]["total"] == 1
    # 精确参数字节精确：provider 枚举校验不吃大小写
    assert _get(c, provider="relay").json()["data"]["total"] == 2
    assert _get(c, provider="Relay").status_code == 400


# ---- 参数校验矩阵（400 invalid_request，§1.2）----

_BAD_PARAMS = [
    {"limit": "201"}, {"limit": "0"}, {"limit": "abc"},
    {"page": "0"}, {"page": "1.5"},
    {"provider": "nope"}, {"failclass": "nope"},
    {"stream": "yes"}, {"superseded": "1"},
    {"status": "abc"}, {"since": "not-a-date"}, {"until": "2026-13-99"},
    {"sort": "up"},
]


def test_param_validation_matrix(tmp_path):
    _seed(tmp_path, [_row()])
    c = _make_app(tmp_path)
    _login(c)
    for qp in _BAD_PARAMS:
        r = _get(c, **qp)
        assert r.status_code == 400, qp
        assert r.json()["error"]["code"] == "invalid_request", qp
    # 正例：合法边界值全过 200
    assert _get(c, limit=200, page=1, provider="relay", failclass="ok",
                stream="false", superseded="false", status="200",
                since="2026-11-30T00:00:00+08:00", until="2026-12-01T00:00:00+08:00",
                sort="asc", q="m1", account="a", model="m", alias="a1",
                ).status_code == 200


# ---- 降级（:362-363）----

def test_missing_activity_file_degraded_empty(tmp_path):
    c = _make_app(tmp_path)
    _login(c)
    r = _get(c)
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["items"] == [] and d["total"] == 0 and d["hasMore"] is False
    assert d["summary"] == {"window": {"count": 0, "capacity": 500}, "models": []}


# ---- 铁律 :360：绝不读 data/admin_audit.log（机械断言）----

def test_never_reads_admin_audit(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "activity.jsonl").write_text(
        json.dumps(_row()) + "\n" + json.dumps(_row(model="m2")) + "\n",
        encoding="utf-8")
    # 哨兵：审计行带独有标记，一旦被并进 items 会现形
    (data / "admin_audit.log").write_text(
        json.dumps({"act": _SENTINEL, "at": "2026-11-30T10:00:00+08:00"}) + "\n",
        encoding="utf-8")
    c = _make_app(tmp_path)
    _login(c)
    real_open = pathlib.Path.open

    def spy_open(self, *a, **k):
        if self.name == "admin_audit.log":
            raise AssertionError(f"admin_audit.log 被读取（铁律 :360）：{self}")
        return real_open(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "open", spy_open)
    r = _get(c)
    assert r.status_code == 200
    assert r.json()["data"]["total"] == 2          # 只数 activity.jsonl 的行
    assert _SENTINEL not in r.text                 # 哨兵绝不混入响应
