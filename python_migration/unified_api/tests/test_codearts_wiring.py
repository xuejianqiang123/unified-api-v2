"""codearts 真接线 P3 单测：selector 单账号语义 / dispatch 注入缝 / 零跳变守卫 / 触发点。

PR1 零跳变：DISPATCH_WIRED.codearts 仍 False、现役 trae/relay/workbuddy 形状不变、
未注入 client/cred → codearts 候选走未接线 None。接能力不接生产装配。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import (auth, codearts_client, prod_config,
                                          prod_dispatch, relay, session_router)
from python_migration.unified_api.account_source import AccountSource
from python_migration.unified_api.prod_dispatch import ProviderDispatcher
from python_migration.unified_api.testkit import FakeFS

_UTC = timezone.utc
_CRED = {"name": "hw", "access_key_id": "AK", "secret_access_key": "SK",
         "security_token": "STS", "expires_at": "2099-01-01T00:00:00Z"}


def _source(*, loader=None):
    from python_migration.unified_api import pool
    clock = FakeClock()
    p = pool.Pool(clock=clock, fs=FakeFS(clock))
    r = session_router.Router(clock=lambda: datetime(2026, 12, 3, tzinfo=_UTC),
                              uid_source=lambda: p.available_uids())
    return AccountSource(p, {}, r, codearts_loader=loader)


# ---- selector 单账号语义（不走池） ----

def test_select_codearts_no_loader_returns_none():
    assert _source().select_codearts() is None  # PR1 未注入 → None


def test_select_codearts_returns_sole_credential():
    src = _source(loader=lambda: _CRED)
    assert src.select_codearts() == _CRED


def test_select_codearts_loader_failure_returns_none_not_empty():
    def boom():
        raise OSError("vault missing")
    assert _source(loader=boom).select_codearts() is None


def test_select_codearts_does_not_touch_pool_selection():
    # codearts 走独立方法，不走 select()（realm/groups 池选号）
    src = _source(loader=lambda: _CRED)
    assert src.select("cn:m", [], "") is None  # 池空 → workbuddy 路径 None


# ---- dispatch 注入缝 ----

def _dispatcher(**kwargs):
    cfg = prod_config.ProdConfig(listen="127.0.0.1:8900", api_key="k")
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""), state={"endpoints": []}))
    return ProviderDispatcher(cfg, relay.FakeTransport(), rclient, **kwargs)


def _resolved(provider="codearts"):
    return {"model": "m", "providers": [provider], "model_by_provider": {provider: "m"}}


def test_codearts_unwired_without_client_zero_jump():
    d = _dispatcher()
    out = d.dispatch(b'{"model":"m"}', "", "a", _resolved())
    assert any(a.get("wired") is False for a in out.attempts)  # 未接线语义保持
    assert out.status == 503


def test_codearts_injected_cred_and_client_reaches_branch():
    # 注入 fake client + cred → codearts 分支被消费（返回非 None outcome）
    class FakeCA:
        def chat(self, cred, body, accept, model=""):
            assert cred == _CRED and "X-Session-Id" not in (accept or "")
            return relay.Response(200, b'{"choices":[]}')
    d = _dispatcher(codearts_client=FakeCA(), codearts_account=_CRED)
    out = d.dispatch(b'{"model":"m"}', "", "a", _resolved(), session_id="INTERNAL-SECRET")
    assert out.status == 200 and out.ok
    assert json.dumps(out.attempts).find("INTERNAL-SECRET") < 0  # session_id 不进 attempts


def test_codearts_no_cred_with_client_is_unwired():
    # client 注入但 cred 缺省 → dispatch_codearts 返回 None（未接线，不造空凭据）
    d = _dispatcher(codearts_client=object())
    out = d.dispatch(b'{"model":"m"}', "", "a", _resolved())
    assert any(a.get("wired") is False for a in out.attempts)


# ---- 零跳变守卫 ----

def test_dispatch_wired_codearts_and_workbuddy_now_true():
    # 2026-12-04 四家分发接线：workbuddy/codearts 已在生产 dispatcher 注入 client → True
    assert prod_dispatch.DISPATCH_WIRED["codearts"] is True
    assert prod_dispatch.DISPATCH_WIRED["workbuddy"] is True
    assert prod_dispatch.DISPATCH_WIRED["trae"] is True
    assert prod_dispatch.DISPATCH_WIRED["relay"] is True
    assert prod_dispatch.DISPATCH_WIRED["doubao"] is True
    assert prod_dispatch.DISPATCH_WIRED["loomy"] is True


def test_codearts_loader_reads_fresh_cred_each_dispatch():
    # codearts STS 会续期：loader 每次 dispatch 读最新凭据，不注入静态快照。
    from python_migration.unified_api import session_router
    from python_migration.oracle.clock import FakeClock
    from python_migration.unified_api import pool as pool_mod
    seen = []

    class FakeCA:
        def chat(self, cred, body, accept, model=""):
            seen.append(cred["security_token"])
            return relay.Response(200, b'{"choices":[]}')

    creds = iter([{"name": "hw", "security_token": "OLD"},
                  {"name": "hw", "security_token": "NEW"}])
    loader = lambda: next(creds)
    cfg = prod_config.ProdConfig(listen="127.0.0.1:8900", api_key="k")
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""), state={"endpoints": []}))
    clock = FakeClock()
    p = pool_mod.Pool(clock=clock, fs=FakeFS(clock))
    rtr = session_router.Router(clock=lambda: datetime(2026, 12, 3, tzinfo=_UTC),
                                uid_source=lambda: p.available_uids())
    source = AccountSource(p, {}, rtr, codearts_loader=loader)
    d = ProviderDispatcher(cfg, relay.FakeTransport(), rclient, selector=source.select,
                           codearts_client=FakeCA(), codearts_loader=source.select_codearts)
    d.dispatch(b'{"model":"m"}', "", "a", _resolved())
    d.dispatch(b'{"model":"m"}', "", "a", _resolved())
    assert seen == ["OLD", "NEW"]  # 每次读最新，续期后不失效


def test_workbuddy_injected_client_reaches_branch():
    # workbuddy client 注入 + selector 选到账号 → 分支被消费；无账号 → 503 不空 Auth 出站。
    class FakeWB:
        def chat(self, a, body, accept=""):
            return relay.Response(200, b'{"choices":[]}')

    d = _dispatcher(workbuddy_client=FakeWB())
    # selector 未注入 → workbuddy 用 fallback workbuddy_account=None → dispatch_workbuddy
    # 以 auth.Auth() 兜底（本测试仅验证 client 注入后分支可达，不验证凭据健康）。
    resolved = {"model": "m", "providers": ["workbuddy"], "model_by_provider": {"workbuddy": "m"}}
    out = d.dispatch(b'{"model":"m"}', "", "a", resolved)
    assert out.status == 200 and out.ok


def test_existing_trae_relay_shape_unchanged():
    # trae 仍走 RealHttpTransport，不受 codearts 缝影响
    cfg = prod_config.ProdConfig(listen="127.0.0.1:8900", api_key="k",
                                 providers={"trae": {"enabled": True, "base_url": "http://x"}})
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""), state={"endpoints": []}))
    tr = relay.FakeTransport([relay.Response(200, b'{"ok":1}')])
    d = ProviderDispatcher(cfg, tr, rclient)
    out = d.dispatch(b'{"model":"m"}', "", "a",
                     {"model": "m", "providers": ["trae"], "model_by_provider": {"trae": "m"}})
    assert out.ok and out.status == 200


# ---- 三类触发点（接能力不接生产装配） ----

def test_chat_entry_calls_ensure_fresh_once_and_keeps_old_on_failure():
    calls = []
    class FakeRefresh:
        def ensure_fresh(self):
            calls.append(1)
            raise RuntimeError("IDE 未开")  # 失败保留旧凭据
    tr = relay.FakeTransport([relay.Response(200, b'{"ok":1}')])
    client = codearts_client.CodeArtsClient(tr, refresh_manager=FakeRefresh())
    client.chat(_CRED, b'{"model":"m"}')
    assert calls == [1]  # 只调一次、不重放
    assert tr.calls[0]["headers"]  # 仍发出请求（用旧凭据）


def test_chat_401_does_not_trigger_second_refresh():
    # 401 是响应，chat 不做「失败后 refresh 重放」——只有入口 ensure_fresh 一次
    calls = []
    class FakeRefresh:
        def ensure_fresh(self):
            calls.append(1)
            return _CRED
    tr = relay.FakeTransport([relay.Response(401, b'{"error":"unauthorized"}')])
    client = codearts_client.CodeArtsClient(tr, refresh_manager=FakeRefresh())
    resp = client.chat(_CRED, b'{}')
    assert resp.status == 401 and calls == [1]  # 无第二次 refresh


def test_background_tick_helper_is_daemon_and_stoppable():
    # 触发点②：显式调用才启（PR1 不调用），daemon 线程，stop 闭包可停。
    import threading
    from python_migration.unified_api.codearts_refresh import start_background_refresh
    class NoopMgr:
        def ensure_fresh(self, *, takeover: bool = False):
            pass
    stop = start_background_refresh(NoopMgr(), interval_seconds=3600)
    alive = [t for t in threading.enumerate() if t.name == "codearts-refresh"]
    assert alive and alive[0].daemon is True
    stop()
    stop()  # 幂等


def test_background_tick_passes_takeover_true_to_manager():
    # 生产必须显式 takeover=True：默认 False 会走 refresh_from_ide() 无条件抄回 IDE
    # 旧凭据，反向覆盖 STS 换发的新 token（IDE 与 vault 不同步时已踩过）。锁住该传参。
    import time
    from python_migration.unified_api.codearts_refresh import start_background_refresh
    seen: list[bool] = []

    class Recorder:
        def ensure_fresh(self, *, takeover: bool = False):
            seen.append(takeover)

    stop = start_background_refresh(Recorder(), interval_seconds=0.05, takeover=True)
    try:
        time.sleep(0.25)
    finally:
        stop()
    assert seen and all(t is True for t in seen)
