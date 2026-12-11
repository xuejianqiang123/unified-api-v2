"""Loomy 繁忙自愈重试判据（2026-12-11，社区 dsh-router-loomy §7.3 借鉴）。

锁定：
- V1 transient 失败 2s/4s 重试，成功即停；
- V2 三次全 transient → 用尽 2 次重试后放弃；
- V3 非 transient（model_unavailable/bad_request）不重试；
- V4 成功不重试、None 不重试；
- V5 dispatch 端到端：loomy 前2次 502 第3次 200 → 交付 loomy、零跨平台；
- V6 重试耗尽 → 按铁律 L2 落 workbuddy，attempts 含 3 条 loomy；
- V7 其他 provider 不启用重试（零跳变）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import (  # noqa: E402
    failclass, loomy_retry, prod_config, prod_dispatch, relay,
)

_OK = (b'{"id":"c1","object":"chat.completion","model":"m",'
       b'"choices":[{"index":0,"message":{"role":"assistant","content":"OK"},'
       b'"finish_reason":"stop"}]}')
_ERR = b'{"code":"CHAT_SUBMISSION_CONFLICT","desc":"conflict"}'


class _Outcome:
    def __init__(self, cls: str):
        self.cls = cls
        self.ok = (cls == failclass.OK)
        self.status = 200 if self.ok else 502
        self.body = _OK if self.ok else _ERR


def _slept_ret(delays_seen: list[float]):
    return lambda d: delays_seen.append(d)


def _cfg():
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "k", "aliases": {},
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"}},
    })
    return prod_config.load_prod_config(raw.encode())


def _resolved(*providers):
    provs = list(providers) or ["loomy"]
    return {"model": "m", "providers": provs, "model_by_provider": {p: "m" for p in provs}}


class _StubRelay:
    def pool_ref(self): return None
    def health(self): return (1, 1)


def _dispatcher(loomy_statuses: list[int], *, retry, trae_ok=True):
    seq = list(loomy_statuses)

    class FakeTransport:
        def send(self, req):
            st = seq.pop(0) if seq else 200
            if st == 200:
                return relay.Response(200, _OK, {"Content-Type": ["text/event-stream"]})
            # 模拟上游 200+JSON 业务错误（dispatch 会归一 502 transient）
            return relay.Response(200, _ERR, {"Content-Type": ["application/json"]})

    class FakeLoomy:
        def __init__(self):
            self.api_url = "https://loomy.test/web/api/chat/completions"
            self.transport = FakeTransport()

    trae_resp = relay.Response(200, _OK, {"Content-Type": ["application/json"]}) if trae_ok else None
    trae_t = relay.FakeTransport([trae_resp] if trae_resp else [])
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""), state={"endpoints": []}))
    d = prod_dispatch.ProviderDispatcher(
        _cfg(), trae_t, rclient,
        loomy_client=FakeLoomy(), loomy_loader=lambda: {"name": "local", "cookie": "x"},
        loomy_retry=retry)
    return d, trae_t, seq


# ---- V1-V4 重试组件 ----
def test_v1_transient_retries_then_ok():
    seen = []
    r = loomy_retry.LoomyRetry(sleep_fn=_slept_ret(seen))
    calls = {"n": 0}

    def once():
        calls["n"] += 1
        return _Outcome(failclass.TRANSIENT if calls["n"] < 3 else failclass.OK)

    out = r(once)
    assert out.ok and calls["n"] == 3 and seen == [2.0, 4.0]


def test_v2_exhausts_two_retries():
    seen = []
    r = loomy_retry.LoomyRetry(sleep_fn=_slept_ret(seen))
    calls = {"n": 0}

    def once():
        calls["n"] += 1
        return _Outcome(failclass.TRANSIENT)

    out = r(once)
    assert not out.ok and calls["n"] == 3 and seen == [2.0, 4.0]


def test_v3_non_transient_no_retry():
    for cls in (failclass.MODEL_UNAVAILABLE, failclass.BAD_REQUEST, failclass.RATE_LIMIT):
        seen = []
        calls = {"n": 0}

        def once():
            calls["n"] += 1
            return _Outcome(cls)

        loomy_retry.LoomyRetry(sleep_fn=_slept_ret(seen))(once)
        assert calls["n"] == 1 and seen == [], f"{cls} 不应重试"


def test_v4_ok_and_none_no_retry():
    calls = {"n": 0}

    def once():
        calls["n"] += 1
        return _Outcome(failclass.OK)

    assert loomy_retry.LoomyRetry(sleep_fn=lambda d: None)(once).ok
    assert calls["n"] == 1
    assert loomy_retry.LoomyRetry(sleep_fn=lambda d: None)(lambda: None) is None


# ---- V5-V6 dispatch 端到端 ----
def test_v5_loomy_transient_retry_no_cross_platform():
    r = loomy_retry.LoomyRetry(sleep_fn=lambda d: None)
    d, trae_t, _seq5 = _dispatcher([502, 502, 200], retry=r)
    out = d.dispatch(b'{"model":"m","messages":[{"role":"user","content":"hi"}]}', "application/json", "a", _resolved("loomy", "trae"))
    assert out.ok and out.provider == "loomy", f"重试后应 loomy 交付: {out.provider}"
    assert len(trae_t.calls) == 0, "成功重试不得跨平台"


def test_v6_exhausted_then_cross_platform():
    r = loomy_retry.LoomyRetry(sleep_fn=lambda d: None)
    d, trae_t, seq = _dispatcher([502, 502, 502], retry=r)
    out = d.dispatch(b'{"model":"m","messages":[{"role":"user","content":"hi"}]}', "application/json", "a", _resolved("loomy", "trae"))
    assert out.ok and out.provider == "trae", "重试耗尽才跨平台"
    assert len(trae_t.calls) == 1
    # 重试发生在 _call_once 内部，attempts 聚合记 1 条 loomy 候选失败（既有语义）；
    # 真实尝试次数由 FakeTransport 计数钉住。
    assert len(seq) == 0, "3 次 loomy 尝试应全部发出"
    loomy_attempts = [a for a in out.attempts if a.get("provider") == "loomy"]
    assert len(loomy_attempts) == 1, f"attempts 聚合记 1 条 loomy 候选失败: {out.attempts}"


# ---- V7 其他 provider 零跳变 ----
def test_v7_other_provider_no_retry():
    class FakeCA:
        def __init__(self): self.n = 0
        def chat(self, cred, body, accept, model=""):
            self.n += 1
            return relay.Response(400, _ERR, {"Content-Type": ["application/json"]})
    ca = FakeCA()
    rclient = relay.Client(relay.Pool(relay.Options(state_file=""), state={"endpoints": []}))
    d = prod_dispatch.ProviderDispatcher(
        _cfg(), relay.FakeTransport([]), rclient,
        codearts_client=ca, codearts_account={"name": "codearts", "access_key_id": "ak",
                                              "secret_access_key": "sk", "security_token": "sts"},
        loomy_retry=loomy_retry.LoomyRetry(sleep_fn=lambda d: None))
    out = d.dispatch(b'{"model":"m","messages":[{"role":"user","content":"hi"}]}', "application/json", "a", _resolved("codearts"))
    assert ca.n == 1, "非 loomy 不得重试"


# ---- V8 冲突自愈：transient 失败清 conversationId，下次用空 cid 重建会话 ----
def test_v8_clear_conv_on_transient():
    """社区无状态模式借鉴：上游 task 冲突时清本地会话键，重试走空 cid。"""
    from python_migration.unified_api import loomy_client as lc
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        st = lc.ConversationStore(Path(td) / "conv.json")
        st.set("s", "m", "acc", "cid-old")
        assert st.get("s", "m", "acc") == "cid-old"
        assert st.clear("s", "m", "acc") is True
        assert st.get("s", "m", "acc") == ""
        assert st.clear("s", "m", "acc") is False, "幂等"


def test_v8b_retry_invokes_on_transient_hook():
    seen = []
    calls = {"n": 0}

    def once():
        calls["n"] += 1
        return _Outcome(failclass.TRANSIENT if calls["n"] < 2 else failclass.OK)

    r = loomy_retry.LoomyRetry(sleep_fn=lambda d: None)
    out = r(once, on_transient=lambda o: seen.append(calls["n"]))
    assert out.ok and seen == [1], f"每次 transient 应触发清会话钩子: {seen}"
