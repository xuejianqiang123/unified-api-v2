"""T2 判据（Validation-First，2026-12-09）：watchdog 探活端点不得绑定业务号池态。

S2 根因（对抗式评审取证）：prod_gateway.py:293-312 的 /healthz 是 Go 平移的
readiness（号池 servable 才 200）。watchdog.py:144 `http_healthy` 把 503 判假死，
号池耗尽/全占满时 503 属正确业务态，重启不重置磁盘号池 → 重启风暴。

修复契约：
- 新增 `GET /healthz/live`：纯 liveness，恒 200，body 含 `service` 与
  `{"live": true}`；不读 account_pool、不鉴权（与 /healthz 同属公开探活端点）。
- `watchdog.HTTP_HEALTH_PATH` 改指该 liveness 路径；旧 /healthz 的 G2 readiness
  语义（空池 503 / 形状 / X-Service）逐字节不变。

判据同时覆盖「号池空」「号池全占满」两种 503 业务态下 liveness 仍 200。
"""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import (  # noqa: E402
    pool as pool_mod, prod_config, prod_gateway, relay, shadow_auth, watchdog,
)
from python_migration.unified_api.testkit import FakeFS  # noqa: E402

TEST_KEY = "sk-liveness-selftest-5c1e9"


def _app(account_pool=None):
    cfg_raw = (
        b'{"listen":"127.0.0.1:8900","api_key":"' + TEST_KEY.encode() + b'",'
        b'"aliases":{"m1":{"providers":["trae"]}},'
        b'"providers":{"trae":{"enabled":true,"base_url":"http://127.0.0.1:8000"}},'
        b'"pool":{"selection_mode":"priority"},"session_sticky":{"enabled":false}}')
    cfg = prod_config.load_prod_config(cfg_raw)
    old = shadow_auth.load_api_key
    shadow_auth.load_api_key = lambda: TEST_KEY
    try:
        pool = pool_mod.Pool(clock=FakeClock(), fs=FakeFS(FakeClock()))
        t = relay.FakeTransport()
        return prod_gateway.build_prod_app(
            cfg, relay.Client(pool, transport=t), FakeFS(), trae_transport=t,
            account_pool=account_pool)
    finally:
        shadow_auth.load_api_key = old


def test_t2a_watchdog_probe_path_is_liveness_endpoint():
    assert watchdog.HTTP_HEALTH_PATH == "/healthz/live", \
        "watchdog 必须探纯 liveness 端点，当前=%s" % watchdog.HTTP_HEALTH_PATH


def test_t2b_empty_pool_readiness_503_but_liveness_200():
    c = TestClient(_app(account_pool=None))
    assert c.get("/healthz").status_code == 503, "G2 readiness 语义不得被改坏"
    r = c.get("/healthz/live")
    assert r.status_code == 200, \
        "空号池是正确业务态，watchdog 探针必须 200，实际=%s" % r.status_code
    assert r.headers.get("X-Service") == "workbuddy2api"
    d = r.json()
    assert d.get("live") is True and d.get("service") == "workbuddy2api", d


def test_t2c_exhausted_pool_readiness_503_but_liveness_200():
    clock = FakeClock()
    p = pool_mod.Pool(clock=clock, fs=FakeFS(clock))
    p.set_max_in_flight(1)
    p.add("u1", "cn")
    assert p.acquire("u1") is True
    c = TestClient(_app(account_pool=p))
    assert c.get("/healthz").status_code == 503, "全占满时 readiness 503 是正确口径"
    assert c.get("/healthz/live").status_code == 200, \
        "号池全占满不得让 watchdog 判假死并重启"


def test_t2d_liveness_is_public_no_auth():
    r = TestClient(_app(account_pool=None)).get("/healthz/live")
    assert r.status_code == 200, "探活端点裸请求必须放行（非 401）"


def test_t2e_http_healthy_uses_liveness_path_by_default():
    calls = []

    def fetch(url, timeout):
        calls.append(url)
        return 200

    assert watchdog.http_healthy(watchdog.GW_PORT, fetch=fetch) is True
    assert calls and calls[0].endswith("/healthz/live"), calls
