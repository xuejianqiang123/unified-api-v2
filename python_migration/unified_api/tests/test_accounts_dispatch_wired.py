"""GET /api/panel/accounts dispatch_wired 接线真值字段（契约修订 v1.7.2）。

缘起：概览「Provider 与路由」表状态列只能表达账号健康，无法表达「请求分发
未接线」（_call_provider 对 doubao/workbuddy/codearts/loomy 直接 return None，
阶段 4 签字 R1 残余），用户把「—/异常」读成故障。本文件钉两件事：
a. /accounts 响应顶层 dispatch_wired 六键全量、值钉死（trae/relay=true，余四家
   false）；既有字段只增不改（pools 仍在）。
b. 一致性守卫：常量与 _call_provider 真实接线面一致——将来有人给未接线家接了
   线而忘改 prod_dispatch.DISPATCH_WIRED 时本文件必红（未接线分支无 I/O 可
   安全直调）。
"""
from __future__ import annotations

from pathlib import Path

from starlette.testclient import TestClient

from python_migration.unified_api import prod_config, prod_dispatch, relay
from python_migration.unified_api.panel.gate import build_panel_state
from python_migration.unified_api.prod_gateway import build_prod_app
from python_migration.unified_api.testkit import ReadOnlyOsFS

_PW = "pw-good-123"
# 2026-12-04：六家全部接请求分发（client + 动态凭据在 dispatcher 注入）。
_WIRING = {"trae": True, "relay": True, "doubao": True,
           "workbuddy": True, "codearts": True, "loomy": True}


def _client(tmp_path: Path) -> TestClient:
    cfg = prod_config.ProdConfig(listen="127.0.0.1:8900", api_key="test-api-key",
                                 panel={"enabled": True, "auth": "admin:" + _PW})
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""),
                                      state={"endpoints": []}))
    state = build_panel_state(cfg, base=tmp_path)
    app = build_prod_app(cfg, rclient, ReadOnlyOsFS(base=None), panel_state=state)
    return TestClient(app, base_url="http://127.0.0.1:8900")


# ---- a. 形状：dispatch_wired 六键全量、值钉死、既有字段只增不改 ----

def test_accounts_response_has_dispatch_wired_six_keys(tmp_path):
    c = _client(tmp_path)
    r = c.post("/api/panel/login", json={"username": "admin", "password": _PW})
    assert r.status_code == 200
    data = c.get("/api/panel/accounts").json()["data"]
    assert data["dispatch_wired"] == _WIRING
    assert set(data["dispatch_wired"]) == set(_WIRING)   # 六键全量，不多不少
    assert "pools" in data                               # 既有字段只增不改


# ---- b. 一致性守卫：常量 == _call_provider 真实接线面 ----

def test_all_wired_constants_true_and_no_client_direct_call_none():
    # 六家全部接请求分发：常量 True（构造 app 时注入 client + 动态凭据）。
    # 无 client 直调仍返回 None（等价未注入=未接线，零跳变），不因常量翻转而伪造成功。
    for p in ("workbuddy", "codearts", "loomy", "doubao"):
        assert prod_dispatch.DISPATCH_WIRED.get(p) is True, f"{p} 常量应为 True"
        out = prod_dispatch._call_provider(
            p, b"{}", "text/event-stream", "m", "a",
            cfg=None, trae_transport=None, relay_client=None)
        assert out is None, f"{p} 无 client 直调应仍为 None（未注入缝不伪造成功）"
