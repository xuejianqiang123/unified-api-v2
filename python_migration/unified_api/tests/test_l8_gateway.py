"""L8 当日积分预算闸整链测试（拍板⑪A 五条锁定的接线面）。

覆盖：chat 闸（429 daily_budget_exceeded 文案形 / 上游不被打）/ **闸先于 body**
（被拒的请求一次都不读请求体——Go budgetProbeReader 同判据）/ 被拒也计用量
（Go addReq 在闸前，净效果每请求恰计一次）/ done() 记账唯一出口（含幂等守卫）/
/status daily_budget 真值与关闭态 / 配置侧负值拒启动文案 /
面板测试台闸（Go panel.go:719-726 复用统一入口，面板信封形 429 + 审计 + 计数）。

闸语义本体（严格小于/观测下界/负值不倒扣/CST 日界）归 test_budget.py。
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import (  # noqa: E402
    budget as budget_mod, chat_core, prod_config, prod_gateway, relay,
    shadow_auth, usage_stats,
)
from python_migration.unified_api.panel.audit import AuditLog  # noqa: E402
from python_migration.unified_api.panel.gate import build_panel_state  # noqa: E402
from python_migration.unified_api.panel.session import SessionStore  # noqa: E402

TEST_KEY = "sk-l8-test"
_PW = "pw-good-123"
_MSG = [{"role": "user", "content": "hi"}]

JSON_OK = (b'{"id":"c1","object":"chat.completion","model":"glm-5.3-real",'
           b'"choices":[{"index":0,"message":{"role":"assistant","content":"REAL"},'
           b'"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":2}}')


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch):
    monkeypatch.setattr(shadow_auth, "load_api_key", lambda: TEST_KEY)


class ReadOnlyFsMem:
    def exists(self, path): return False

    def read_bytes(self, path): return b"{}"


def _cfg():
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": TEST_KEY,
        "aliases": {"glm-5.3": {"providers": ["trae"], "model": "glm-5.3-real"}},
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"}},
        "panel": {"enabled": True, "auth": "admin:" + _PW},
    }).encode()
    return prod_config.load_prod_config(raw)


def _capture_usage(monkeypatch):
    """捕获 build_prod_app 内部构造的 UsageStats 实例（断言被拒也计用量）。"""
    real = usage_stats.UsageStats
    holder: dict = {}

    def _factory(*a, **kw):
        holder["inst"] = real(*a, **kw)
        return holder["inst"]

    monkeypatch.setattr(usage_stats, "UsageStats", _factory)
    return holder


def _app(transport, daily, monkeypatch, tmp_path=None, capture=False):
    holder = _capture_usage(monkeypatch) if capture else {}
    cfg = _cfg()
    client = relay.Client(
        relay.Pool(relay.Options(state_file=""), clock=FakeClock(),
                   state={"endpoints": []}), transport=transport)
    if tmp_path is not None:
        state = build_panel_state(
            cfg, base=tmp_path, audit=AuditLog(tmp_path / "admin_audit.log"),
            now=lambda: 1_000_000.0, store=SessionStore(now=lambda: 1_000_000.0))
    else:
        state = None
    app = prod_gateway.build_prod_app(
        cfg, client, ReadOnlyFsMem(), trae_transport=transport,
        panel_state=state, daily_budget=daily)
    return app, holder


def _client(app):
    return TestClient(app, headers={"Authorization": "Bearer " + TEST_KEY})


def _msg(stream=False):
    return {"model": "glm-5.3", "stream": stream, "messages": _MSG}


def _exhausted(limit=5.0) -> budget_mod.DailyBudget:
    b = budget_mod.DailyBudget(limit)
    b.add(limit, True)  # 恰好到顶（Go TestChatRejectedWhenBudgetExhausted 同款）
    return b


def _with_receive_probe(app):
    """把「请求体被读了几次」变成可断言事实（Go budgetProbeReader 同判据）。

    状态码只能区分「读了并失败」与「没读」，区分不了「读了但忽略错误」——
    那同样会把几十 MB 白读进内存。故直接数 receive 调用。
    """
    counter = {"reads": 0}

    async def wrapper(scope, receive, send):
        async def counting_receive():
            counter["reads"] += 1
            return await receive()
        await app(scope, counting_receive, send)

    return wrapper, counter


# ---------------------------------------------------------------- chat 闸


def test_chat_429_when_budget_exhausted(monkeypatch):
    transport = relay.FakeTransport([relay.Response(200, JSON_OK)])
    daily = _exhausted(5.0)
    app, _ = _app(transport, daily, monkeypatch)
    r = _client(app).post("/v1/chat/completions", json=_msg())
    assert r.status_code == 429
    body = r.json()["error"]
    assert body["code"] == "daily_budget_exceeded"
    assert body["type"] == "api_error"
    # 错误文案要带用量与上限，否则运维只知道被拒、不知道离阈值多远。
    assert body["message"] == ("daily credit budget exhausted (used 5.00 of 5.00, "
                               "resets at 00:00 CST)")
    assert transport.calls == [], "被预算挡下的请求不得打到上游"
    _, _, rejected = daily.snapshot()
    assert rejected == 1, "拒绝次数应被记录"


def test_gate_precedes_body_read(monkeypatch):
    transport = relay.FakeTransport()
    app, _ = _app(transport, _exhausted(5.0), monkeypatch)
    wrapper, probe = _with_receive_probe(app)
    c = TestClient(wrapper, headers={"Authorization": "Bearer " + TEST_KEY})
    r = c.post("/v1/chat/completions", content=json.dumps(_msg()).encode())
    assert r.status_code == 429
    assert probe["reads"] == 0, "被拒的请求不得读请求体（否则大 body 会被白读进内存）"


def test_rejected_request_still_counted_in_usage(monkeypatch):
    """Go addReq 在闸前：被预算拒掉的请求也计用量（净效果每请求恰计一次）。"""
    transport = relay.FakeTransport()
    app, holder = _app(transport, _exhausted(5.0), monkeypatch, capture=True)
    r = _client(app).post("/v1/chat/completions", json=_msg())
    assert r.status_code == 429
    snap = holder["inst"].snapshot()
    assert snap["total_req"] == 1, f"被拒也计用量, got {snap}"


def test_admitted_below_limit_reaches_upstream_and_counts_once(monkeypatch):
    transport = relay.FakeTransport([relay.Response(200, JSON_OK)])
    daily = budget_mod.DailyBudget(5.0)
    daily.add(4.99, True)  # 未到上限
    app, holder = _app(transport, daily, monkeypatch, capture=True)
    r = _client(app).post("/v1/chat/completions", json=_msg())
    assert r.status_code != 429, "未到上限不应被拦"
    assert len(transport.calls) == 1, "未到上限的请求应打到上游"
    snap = holder["inst"].snapshot()
    assert snap["total_req"] == 1, f"放行路径也恰好计一次, got {snap}"


def test_body_read_on_admitted_path(monkeypatch):
    """对照组：放行时请求体正常被读（探针不是永远 0 的假探针）。"""
    transport = relay.FakeTransport([relay.Response(200, JSON_OK)])
    app, _ = _app(transport, budget_mod.DailyBudget(5.0), monkeypatch)
    wrapper, probe = _with_receive_probe(app)
    c = TestClient(wrapper, headers={"Authorization": "Bearer " + TEST_KEY})
    r = c.post("/v1/chat/completions", content=json.dumps(_msg()).encode())
    assert r.status_code == 200
    assert probe["reads"] >= 1, "放行路径必须真的读了请求体（探针对照组）"


# ---------------------------------------------------------------- done() 记账


def _outcome_with_usage(usage: dict | None) -> SimpleNamespace:
    body = json.dumps({"choices": [], "usage": usage}).encode() if usage is not None \
        else b'{"choices":[]}'
    return SimpleNamespace(body=body, chunks=(), provider="", account="",
                           headers={})


def test_recorder_books_observed_credit():
    """done() 记账唯一出口（Go TestChatStatDoneAccumulatesBudget 镜像）：
    只在 hasCredit 时累加。"""
    b = budget_mod.DailyBudget(100)
    rec = chat_core.make_recorder(None, None, "m", None, False, time.monotonic(),
                                  daily_budget=b)
    rec(200, "OK", _outcome_with_usage({"prompt_tokens": 1, "credit": 3.5}))
    used, _, _ = b.snapshot()
    assert used == 3.5, f"done() 应把 credit 计入预算, used={used}"

    # 对照组：usage 里没有 credit 字段（未观测）→ 不得计入。
    rec2 = chat_core.make_recorder(None, None, "m", None, False, time.monotonic(),
                                   daily_budget=b)
    rec2(200, "OK", _outcome_with_usage({"prompt_tokens": 1}))
    used, _, _ = b.snapshot()
    assert used == 3.5, f"未观测的扣费不得计入, used={used}"


def test_recorder_idempotent_go_done_guard():
    """Go chatStat.logged 守卫（logging.go:67-71）：done() 重复调用不得重复记账。"""
    b = budget_mod.DailyBudget(100)
    rec = chat_core.make_recorder(None, None, "m", None, False, time.monotonic(),
                                  daily_budget=b)
    rec(200, "OK", _outcome_with_usage({"credit": 3.5}))
    rec(200, "OK", _outcome_with_usage({"credit": 3.5}))
    used, _, _ = b.snapshot()
    assert used == 3.5, f"done() 重复调用不得重复记账, used={used}"


# ---------------------------------------------------------------- /status 真值


def test_status_daily_budget_truth(monkeypatch):
    daily = budget_mod.DailyBudget(42)
    daily.add(7.25, True)
    daily.admit()  # 未到顶，不记拒绝
    app, _ = _app(relay.FakeTransport(), daily, monkeypatch)
    r = _client(app).get("/status")
    assert r.status_code == 200
    db = r.json()["daily_budget"]
    assert db["used"] == 7.25 and db["limit"] == 42 and db["rejected"] == 0
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", db["day"])
    assert db["day"] == budget_mod.cst_day(datetime.now(timezone.utc))


def test_status_daily_budget_zero_when_disabled(monkeypatch):
    """闸关闭也要透出该字段（limit=0 即不限）——观察模式先看真实日耗再定阈值。"""
    app, _ = _app(relay.FakeTransport(), budget_mod.DailyBudget(0), monkeypatch)
    r = _client(app).get("/status")
    assert r.status_code == 200
    db = r.json()["daily_budget"]
    assert db["limit"] == 0 and db["used"] == 0 and db["rejected"] == 0


# ---------------------------------------------------------------- 配置侧


def test_config_negative_limit_rejected_with_go_verbatim():
    raw = json.dumps({"aliases": {}, "budget": {"daily_credit_limit": -1}}).encode()
    with pytest.raises(ValueError) as ei:
        prod_config.load_prod_config(raw)
    assert str(ei.value) == "budget.daily_credit_limit: -1 不得为负；0 = 关闭该闸（不限）"


def test_config_zero_limit_not_coerced():
    """0 = 「不限」哨兵不回落默认（把 0 改写成默认上限 = 在老部署上凭空开始拒请求）。"""
    raw = json.dumps({"aliases": {}, "budget": {"daily_credit_limit": 0}}).encode()
    cfg = prod_config.load_prod_config(raw)
    assert cfg.daily_credit_limit == 0.0
    assert budget_mod.DailyBudget(cfg.daily_credit_limit).admit(), "0 = 关闭态永远放行"


def test_config_non_numeric_limit_rejected():
    raw = json.dumps({"aliases": {}, "budget": {"daily_credit_limit": "10"}}).encode()
    with pytest.raises(ValueError, match="需为数字"):
        prod_config.load_prod_config(raw)


# ---------------------------------------------------------------- 面板测试台闸


def _panel_make(monkeypatch, tmp_path, daily, transport=None):
    transport = transport or relay.FakeTransport([relay.Response(200, JSON_OK)])
    app, holder = _app(transport, daily, monkeypatch, tmp_path=tmp_path, capture=True)
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    assert c.post("/api/panel/login",
                  json={"username": "admin", "password": _PW}).status_code == 200
    return c, transport, holder, tmp_path


def _audit_rows(tmp_path) -> list[dict]:
    p = tmp_path / "admin_audit.log"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def test_panel_gate_429_envelope_and_audit(monkeypatch, tmp_path):
    daily = _exhausted(5.0)
    c, transport, holder, tp = _panel_make(monkeypatch, tmp_path, daily)
    r = c.post("/api/panel/test", json=_msg())
    assert r.status_code == 429
    # 面板信封形（本组失败惯例 {ok:false,error:{code,message}}，与 OpenAI 形分化的
    # 既有契约差异登记）。
    d = r.json()
    assert d["ok"] is False
    assert d["error"]["code"] == "daily_budget_exceeded"
    assert d["error"]["message"] == ("daily credit budget exhausted (used 5.00 of 5.00, "
                                     "resets at 00:00 CST)")
    assert transport.calls == [], "被预算挡下的测试台请求不得打到上游"
    rows = _audit_rows(tp)
    assert rows and rows[-1]["status"] == 429 and rows[-1]["action"] == "panel.test"
    assert rows[-1]["target"] == "", "闸先于 body：target 未解析不编造"
    assert holder["inst"].snapshot()["total_req"] == 1, "被拒也计用量"


def test_panel_gate_precedes_body_read(monkeypatch, tmp_path):
    daily = _exhausted(5.0)
    app, _ = _app(relay.FakeTransport(), daily, monkeypatch, tmp_path=tmp_path)
    wrapper, probe = _with_receive_probe(app)
    c = TestClient(wrapper, base_url="http://127.0.0.1:8900")
    assert c.post("/api/panel/login",
                  json={"username": "admin", "password": _PW}).status_code == 200
    before = probe["reads"]  # 登录请求自己会读 body：断言取增量
    r = c.post("/api/panel/test", content=json.dumps(_msg()).encode())
    assert r.status_code == 429
    assert probe["reads"] == before, "测试台被拒请求同样不得读请求体"


def test_panel_admitted_reaches_forward(monkeypatch, tmp_path):
    daily = budget_mod.DailyBudget(5.0)
    daily.add(4.99, True)  # 未到上限
    c, transport, holder, tp = _panel_make(monkeypatch, tmp_path, daily)
    r = c.post("/api/panel/test", json=_msg())
    assert r.status_code == 200, f"未到上限不应被拦: {r.text}"
    assert len(transport.calls) == 1
    assert holder["inst"].snapshot()["total_req"] == 1
