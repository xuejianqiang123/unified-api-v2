"""账号池接线批地基 PR1 step③④：dispatch 穿线 + selector 失败 503 单测。

验收断言（Spec §1 验收 3 / §2）：
- selector 选中但无号/缺凭证 → 503 作为该候选失败尝试（attempts 带记录），非 wired:False；
- 现役 trae/relay 候选不消费 selector（零行为跳变）；
- sticky key 在 rewrite_model_in_body 之前从原 body 取（Go handler.go:603/630）；
- groups 经 chain_execute→dispatch→selector 穿线。
"""
from __future__ import annotations

import json
from typing import Any

from python_migration.unified_api import auth, failclass, prod_config, prod_dispatch, relay
from python_migration.unified_api.prod_dispatch import ProviderDispatcher


def _cfg(**providers):
    return prod_config.ProdConfig(listen="127.0.0.1:8900", api_key="k", providers=providers)


def _resolved(model="m1", per=None):
    return {"model": model, "providers": ["workbuddy"],
            "model_by_provider": per or {"workbuddy": model}}


def _dispatcher(*, selector=None, workbuddy_client=None, providers=None, pref_fn=None):
    cfg = _cfg(**(providers or {}))
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""),
                                      state={"endpoints": []}))
    return ProviderDispatcher(cfg, relay.FakeTransport(), rclient,
                              selector=selector, workbuddy_client=workbuddy_client,
                              pref_fn=pref_fn)


def test_no_account_returns_503_with_attempt_not_wired_false():
    # selector 返回 None（无号）→ 503 provider_unavailable，attempts 带记录
    calls = []
    def selector(model, groups, sticky, tried):
        calls.append((model, groups, sticky, tried))
        return None
    d = _dispatcher(selector=selector)
    out = d.dispatch(b"{}", "", "a", _resolved())
    assert out.status == 503 and out.cls == failclass.TRANSIENT
    assert out.attempts and out.attempts[-1]["status"] == 503
    assert out.attempts[-1]["reason"] == "no_account"
    assert all(a.get("wired") is not False for a in out.attempts)  # 非未接线语义


def test_selector_gets_groups_and_sticky_key_from_original_body():
    body = json.dumps({"metadata": {"conversationId": "conv-1"},
                       "messages": [{"role": "user", "content": "hi"}],
                       "model": "m1"}).encode()
    seen = {}
    def selector(model, groups, sticky, tried):
        seen.update(model=model, groups=groups, sticky=sticky, tried=tried)
        return None  # 触发 503 短路，只看入参
    d = _dispatcher(selector=selector)
    d.dispatch(body, "", "a", _resolved(), groups=["g1", "g2"])
    assert seen["sticky"] == "conv-1"  # 改写前取的会话键
    assert seen["groups"] == ["g1", "g2"]
    assert seen["model"] == "m1"


def test_sticky_fallback_when_no_conversation_id():
    body = json.dumps({"messages": [{"role": "user", "content": "hi"}],
                       "model": "m1"}).encode()
    seen = {}
    def selector(model, groups, sticky, tried):
        seen["sticky"] = sticky
        return None
    d = _dispatcher(selector=selector)
    d.dispatch(body, "", "a", _resolved())
    assert seen["sticky"].startswith("fb:")


def test_trae_candidate_does_not_consume_selector():
    # 现役 trae 接线（FakeTransport 预设 200），selector 不应被调用
    selector_calls = []
    def selector(*a):
        selector_calls.append(a)
        return auth.Auth(uid="u1")
    cfg = _cfg(trae={"enabled": True, "base_url": "http://x"})
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""), state={"endpoints": []}))
    tr = relay.FakeTransport([relay.Response(200, b'{"ok":1}')])
    d = ProviderDispatcher(cfg, tr, rclient, selector=selector)
    resolved = {"model": "m1", "providers": ["trae"], "model_by_provider": {"trae": "m1"}}
    out = d.dispatch(b'{"model":"m1"}', "", "a", resolved)
    assert out.ok and selector_calls == []  # 现役零跳变


def test_workbuddy_no_client_unwired_even_with_selector():
    # PR1：selector 已注入但 client 未注入 → workbuddy 仍走未接线 None（wired:False）
    def selector(*a):
        return auth.Auth(uid="u1")  # 能选到号
    d = _dispatcher(selector=selector)  # workbuddy_client=None
    out = d.dispatch(b"{}", "", "a", _resolved())
    assert any(a.get("wired") is False for a in out.attempts)  # 未接线语义保持
    assert out.status == 503


def test_dispatch_wired_truth_table_unchanged():
    # 2026-12-04 四家分发接线：workbuddy/codearts 已接请求分发 → True；trae/relay 保持。
    assert prod_dispatch.DISPATCH_WIRED["workbuddy"] is True
    assert prod_dispatch.DISPATCH_WIRED["codearts"] is True
    assert prod_dispatch.DISPATCH_WIRED["trae"] is True
    assert prod_dispatch.DISPATCH_WIRED["relay"] is True
    assert prod_dispatch.DISPATCH_WIRED["loomy"] is True
    assert prod_dispatch.DISPATCH_WIRED["doubao"] is True
