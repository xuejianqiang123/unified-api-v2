"""v1.7 dispatch 消费语义（契约 §1.9 dispatch 消费段）：orderCandidates 同款纯重排。

测试断言素材（team-lead 排产裁决两条，QA Phase 4 会对表）：
① 候选序重排**不按健康账号数重排**（2026-11-21 用户规则：「优先豆包路由失败后再
   workbuddy」= 配置顺序 + 请求级故障转移语义，不是健康优选）；
② 有 override 时候选序真实变化（pref 前置 / 余者保原序补尾 / 不丢候选 / 单候选
   别名不受影响），无 override 时候选序不变。

四条签发语义全落：只消费 override；无 override 不进路由（config 缺省序只展示）；
POST 成功即对后续请求生效（内存视图切换）+ 重启自文件恢复 + 坏档静默回落；
只签顺序重排，不签健康优选。
"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import prod_config, prod_dispatch, prod_gateway, relay  # noqa: E402
from python_migration.unified_api.panel import provider_order  # noqa: E402
from python_migration.unified_api.panel.audit import AuditLog  # noqa: E402
from python_migration.unified_api.panel.gate import build_panel_state  # noqa: E402
from python_migration.unified_api.panel.session import SessionStore  # noqa: E402
from python_migration.unified_api.testkit import ReadOnlyOsFS  # noqa: E402

_PW = "pw-good-123"
_TR = {"Content-Type": ["application/json"]}
_FAIL = b'{"error":"boom"}'  # 500 可重试 → 全候选走完，attempts 露完整访问序


class _StubRelay:
    """relay 分支桩：可控健康账号数 + chat 响应；pool_ref 指向自身（health 口）。"""

    def __init__(self, healthy: int = 5, chat_status: int = 500) -> None:
        self.healthy = healthy
        self.chat_status = chat_status
        self.chat_calls = 0

    def pool_ref(self):
        return self

    def health(self):
        return (self.healthy, 10)

    def chat(self, body, **kw):
        self.chat_calls += 1
        return {"status": self.chat_status, "headers": {},
                "body_b64": base64.b64encode(_FAIL).decode()}


class _FakeActivity:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def record(self, **kw) -> None:
        self.rows.append(kw)


class _ReadOnlyFsMem:
    def exists(self, path):
        return False

    def read_bytes(self, path):
        return b"{}"


def _cfg(aliases):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test-key",
        "aliases": aliases,
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
                      # G3 relay 分发门：既有 relay 分发用例在此开门（同现役 config
                      # enabled=true 口径）；关门态见 test_g3_* 两条。
                      "relay": {"enabled": True, "state_file": ""}},
        "pool": {"selection_mode": "priority"},
        "panel": {"enabled": True, "auth": "admin:" + _PW},
    }).encode()
    return prod_config.load_prod_config(raw)


def _order(out: prod_dispatch.DispatchOutcome) -> list[str]:
    return [a["provider"] for a in out.attempts]


# ---------------------------------------------------------------- orderCandidates 纯重排 ----------------------------------------------------------------

def test_order_candidates_pref_head_tail_no_loss():
    cands = ["doubao", "workbuddy", "trae", "codearts"]
    # pref 内候选按 pref 序前置；其余保候选原序补尾；不丢候选（输出 = cands 排列）。
    out = prod_dispatch.order_candidates(cands, ["codearts", "doubao"])
    assert out == ["codearts", "doubao", "workbuddy", "trae"]
    assert sorted(out) == sorted(cands)
    # pref 含候选外的名：只取交集，不新增不丢。
    assert prod_dispatch.order_candidates(cands, ["loomy", "trae"]) == \
        ["trae", "doubao", "workbuddy", "codearts"]
    # 空 pref / 全不在：候选序原样。
    assert prod_dispatch.order_candidates(cands, []) == cands
    assert prod_dispatch.order_candidates(cands, ["loomy"]) == cands
    # pref 重复元素不致候选重复。
    assert prod_dispatch.order_candidates(cands, ["trae", "trae"]) == \
        ["trae", "doubao", "workbuddy", "codearts"]


def test_order_candidates_single_candidate_untouched():
    for pref in ([], ["workbuddy"], ["relay", "trae"], ["workbuddy", "trae"]):
        assert prod_dispatch.order_candidates(["workbuddy"], pref) == ["workbuddy"]


# ---------------------------------------------------------------- dispatch 消费（素材②） ----------------------------------------------------------------

def test_dispatch_without_override_keeps_alias_order():
    # 无 override（pref_fn 缺席 / 返回 None）不进路由：别名链候选序原样。
    resolved = {"providers": ["doubao", "workbuddy", "loomy"], "model": "m"}
    for d in (
        prod_dispatch.ProviderDispatcher(_cfg({}), relay.FakeTransport([]), _StubRelay()),
        prod_dispatch.ProviderDispatcher(_cfg({}), relay.FakeTransport([]), _StubRelay(),
                                         pref_fn=lambda: None),
    ):
        out = d.dispatch(b"{}", "application/json", "glm-5.3", resolved)
        assert _order(out) == ["doubao", "workbuddy", "loomy"]


def test_dispatch_with_override_reorders_no_loss():
    # 有 override：pref 前置 + 余者保原序补尾 + 不丢候选（真实变化）。
    resolved = {"providers": ["doubao", "workbuddy", "loomy"], "model": "m"}
    d = prod_dispatch.ProviderDispatcher(
        _cfg({}), relay.FakeTransport([]), _StubRelay(), pref_fn=lambda: ["loomy", "doubao"])
    out = d.dispatch(b"{}", "application/json", "glm-5.3", resolved)
    order = _order(out)
    assert order == ["loomy", "doubao", "workbuddy"]  # pref 前置；workbuddy 保原序补尾
    assert sorted(order) == sorted(resolved["providers"])  # 不丢候选


def test_dispatch_single_candidate_alias_unaffected_by_override():
    d = prod_dispatch.ProviderDispatcher(
        _cfg({}), relay.FakeTransport([]), _StubRelay(), pref_fn=lambda: ["relay", "trae"])
    out = d.dispatch(b"{}", "application/json", "glm-5.3",
                     {"providers": ["workbuddy"], "model": "m"})
    assert _order(out) == ["workbuddy"]


# ---------------------------------------------------------------- 素材①：不按健康账号数重排 ----------------------------------------------------------------

def test_candidate_order_not_reordered_by_healthy_account_count():
    aliases = {"kimi-k3": {"providers": ["trae", "relay"], "model": "kimi-real"}}
    cfg = _cfg(aliases)
    # relay 健康账号数 5（远多于 trae）：候选序仍是配置序，不因健康账号多而前置。
    tr = relay.FakeTransport([relay.Response(500, _FAIL, _TR)])
    d = prod_dispatch.ProviderDispatcher(cfg, tr, _StubRelay(healthy=5, chat_status=500))
    out = d.dispatch(b"{}", "application/json", "kimi-k3", aliases["kimi-k3"])
    assert _order(out) == ["trae", "relay"]
    # 反向：override pref [relay, trae] 但 relay 健康账号数只剩 1——pref 仍赢（不是健康优选）。
    tr2 = relay.FakeTransport([relay.Response(500, _FAIL, _TR)])
    d2 = prod_dispatch.ProviderDispatcher(cfg, tr2, _StubRelay(healthy=1, chat_status=500),
                                          pref_fn=lambda: ["relay", "trae"])
    out2 = d2.dispatch(b"{}", "application/json", "kimi-k3", aliases["kimi-k3"])
    assert _order(out2) == ["relay", "trae"]


# ---------------------------------------------------------------- G3 relay enabled 门（对照 trae 门，Go RelayEnabled 语义） ----------------------------------------------------------------

def test_g3_relay_enabled_false_or_missing_is_unwired():
    # providers.relay.enabled=false/缺省 → relay 未接线（等价 Go Chat==nil），候选
    # 跳过中转站落到下一家；缺省值=false 对齐 Go 零值。候选序不受门影响。
    aliases = {"kimi-k3": {"providers": ["relay", "trae"], "model": "kimi-real"}}
    for relay_cfg in ({}, {"enabled": False}):
        raw = json.dumps({
            "listen": "127.0.0.1:8900", "api_key": "sk-test-key", "aliases": aliases,
            "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
                          "relay": relay_cfg},
        }).encode()
        cfg = prod_config.load_prod_config(raw)
        stub = _StubRelay(chat_status=200)
        tr = relay.FakeTransport([relay.Response(200, b'{"ok":1}', _TR)])
        d = prod_dispatch.ProviderDispatcher(cfg, tr, stub)
        out = d.dispatch(b"{}", "application/json", "kimi-k3", aliases["kimi-k3"])
        assert stub.chat_calls == 0        # relay 分支进门即回 None，未发请求
        assert out.provider == "trae"      # 下一家接住
        assert _order(out) == ["relay", "trae"]  # 候选序不变（未接线也留痕）


def test_g3_relay_enabled_true_dispatches():
    # 显式 true → relay 接线参与分发（现役 config 同口径，行为不漂移）。
    aliases = {"kimi-k3": {"providers": ["relay", "trae"], "model": "kimi-real"}}
    cfg = _cfg(aliases)
    stub = _StubRelay(chat_status=200)
    d = prod_dispatch.ProviderDispatcher(cfg, relay.FakeTransport([]), stub)
    out = d.dispatch(b"{}", "application/json", "kimi-k3", aliases["kimi-k3"])
    assert stub.chat_calls == 1 and out.provider == "relay"


# ---------------------------------------------------------------- ProviderOrderView（生效时机三条） ----------------------------------------------------------------

def test_view_restart_recovery_and_bad_file_fallback(tmp_path):
    path = tmp_path / "provider_order.json"
    path.write_text(json.dumps({"order": ["relay", "trae"]}), encoding="utf-8")
    view = provider_order.ProviderOrderView(path)
    assert view.get() == ["relay", "trae"]  # 重启自文件恢复（原样，不补齐不去重）
    snap = view.get()
    snap.append("ghost")  # get() 是副本，不污染视图
    assert view.get() == ["relay", "trae"]
    # 坏档 / 缺失：静默回落「无 override」态（get() None，不炸）。
    path.write_text("{corrupt", encoding="utf-8")
    assert provider_order.ProviderOrderView(path).get() is None
    assert provider_order.ProviderOrderView(tmp_path / "nope.json").get() is None


def test_load_override_fail_closed_rejects_whole_file(tmp_path):
    # G23④：脏档整档拒（Go normalizeProviderOrder 同款）——不部分生效、不静默去重。
    path = tmp_path / "provider_order.json"
    for bad in (json.dumps({"order": []}),            # 空数组
                json.dumps({"order": ["ghost"]}),     # 未注册名
                json.dumps({"order": ["trae", "trae"]}),  # 重复项
                json.dumps({"order": ["trae", "ghost"]}),  # 混入即整档拒
                json.dumps(["trae"]),                 # 裸数组非 {"order":[…]} 形
                json.dumps({"nope": ["trae"]}),       # 缺 order 键
                json.dumps({"order": "trae"}),        # order 非数组
                "{corrupt"):
        path.write_text(bad, encoding="utf-8")
        assert provider_order.load_override(path) is None, bad
        assert provider_order.ProviderOrderView(path).get() is None, bad
    # 合法档原样返回（normalize 只校验不改值：不补齐、不去重、不 casefold）。
    path.write_text(json.dumps({"order": ["relay", "trae"]}), encoding="utf-8")
    assert provider_order.load_override(path) == ["relay", "trae"]


def test_default_order_seed_and_fill(tmp_path):
    # G23①：种子 = 首候选频次 + doubao/workbuddy 双值白名单（Go configProviderOrder）。
    aliases = {"a": {"providers": ["trae", "relay"], "model": "x"},
               "b": {"providers": ["doubao", "trae"], "model": "y"},
               "c": {"providers": ["trae", "doubao"], "model": "z"}}
    assert provider_order.default_order(aliases) == ["doubao"]
    # 首候选全是 trae（白名单无人入选）→ 全空回落 ["doubao","workbuddy"]。
    only_trae = {"a": {"providers": ["trae"]}, "b": {"provider": "trae"}}
    assert provider_order.default_order(only_trae) == ["doubao", "workbuddy"]
    assert provider_order.default_order({}) == ["doubao", "workbuddy"]
    # 展示出口补齐（fill_order）：Go 注册 Order 补尾。
    assert provider_order.fill_order(provider_order.default_order(aliases)) == [
        "doubao", "workbuddy", "trae", "loomy", "codearts", "relay"]


def test_override_subset_keeps_tail_original_order(tmp_path):
    # 手写档（子集序）+ 重启恢复：pref 前置 + 余者保候选原序补尾（不丢候选）。
    path = tmp_path / "provider_order.json"
    path.write_text(json.dumps({"order": ["loomy", "doubao"]}), encoding="utf-8")
    view = provider_order.ProviderOrderView(path)
    d = prod_dispatch.ProviderDispatcher(_cfg({}), relay.FakeTransport([]), _StubRelay(),
                                         pref_fn=view.get)
    out = d.dispatch(b"{}", "application/json", "glm-5.3",
                     {"providers": ["doubao", "workbuddy", "loomy"], "model": "m"})
    assert _order(out) == ["loomy", "doubao", "workbuddy"]


# ---------------------------------------------------------------- POST 即时生效（内存视图切换，端到端） ----------------------------------------------------------------

def test_post_provider_order_switches_view_consumed_by_dispatch(tmp_path):
    aliases = {"glm-5.3": {"providers": ["doubao", "workbuddy", "trae", "codearts"],
                           "model": "glm-5.3-real"}}
    cfg = _cfg(aliases)
    transport = relay.FakeTransport([])
    client = relay.Client(
        relay.Pool(relay.Options(state_file=""), clock=FakeClock(),
                   state={"endpoints": []}), transport=transport)
    state = build_panel_state(
        cfg, base=tmp_path, audit=AuditLog(tmp_path / "admin_audit.log"),
        now=lambda: 1_000_000.0, store=SessionStore(now=lambda: 1_000_000.0))
    # 同一视图对象：POST 路由 set() 与 dispatch pref_fn=view.get 共享（内存视图切换）。
    view = provider_order.ProviderOrderView(tmp_path / "data" / "provider_order.json")
    dispatcher = prod_dispatch.ProviderDispatcher(cfg, transport, _StubRelay(),
                                                  pref_fn=view.get)
    app = prod_gateway.build_prod_app(
        cfg, client, _ReadOnlyFsMem(), trae_transport=transport, panel_state=state,
        activity_log=_FakeActivity(), dispatcher=dispatcher, order_view=view)
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    resolved = aliases["glm-5.3"]
    body = b'{"model":"glm-5.3","messages":[]}'

    # 无 override：别名链候选序原样（不进路由）。
    out = dispatcher.dispatch(body, "application/json", "glm-5.3", resolved)
    assert _order(out) == ["doubao", "workbuddy", "trae", "codearts"]

    assert c.post("/api/panel/login", json={"username": "admin", "password": _PW}).status_code == 200
    r = c.post("/api/panel/provider-order", json={"order": ["trae", "relay"]})
    assert r.status_code == 200 and r.json()["data"] == {
        "order": ["trae", "relay", "workbuddy", "doubao", "loomy", "codearts"],
        "source": "override", "persisted": True}  # 响应 = 展示补齐序（Go 注册 Order 补尾）
    # G26：内存视图吃**提交原样**（raw 进内存与磁盘，路由不吃补齐序）；
    # POST 成功即对后续请求生效，dispatch 不重启即消费新序。
    assert view.get() == ["trae", "relay"]
    out = dispatcher.dispatch(body, "application/json", "glm-5.3", resolved)
    order = _order(out)
    assert order == ["trae", "doubao", "workbuddy", "codearts"]  # pref raw：trae 前置（relay 不在候选），余者保原序
    assert sorted(order) == sorted(resolved["providers"])  # 不丢候选
