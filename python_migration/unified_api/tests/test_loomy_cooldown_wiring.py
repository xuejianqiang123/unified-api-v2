"""loomy provider 级冷却闸接线判据（2026-12-10，性能诊断方案 A）。

现场事故：loomy 账号对 `deepseek-v4-flash-1017` 稳定返回 422（或 2xx 裸 JSON
100003「该模型不在您的可用范围内」），dispatch 每次都把它排在最前先试，上游约
2s 后才失败再 failover——用户每次请求白等约 2s（今日 60 条全部 superseded）。
本文件锁定「稳定失败打冷却 → 窗口内零上游调用 → 到期自动探测一次」的接线契约。

冷却算法复用 `CodeArtsCooldown`（provider 级、指数退避、成功清 streak 不清窗口），
本文件只验**接线缝**（与 test_codearts_cooldown_wiring.py 分工一致）。

变异反证（QA 手工）：
- 删 dispatch 的 loomy 过滤调用 → 冷却跳过用例红；
- 删 422/2xx 业务错误分支的 note_rate_limit → 打窗口用例红；
- 删成功分支的 note_success → 清 streak 用例红。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import (  # noqa: E402
    codearts_cooldown, failclass, loomy_client, prod_config, prod_dispatch, relay,
)

_UTC = timezone.utc
_T0 = datetime(2026, 12, 10, 9, 0, tzinfo=_UTC)
_TR = {"Content-Type": ["application/json"]}
_BODY = (b'{"model":"deepseek-v4-flash-1017","messages":'
         b'[{"role":"user","content":"hi"}]}')
_ACCOUNT = {"name": "local", "cookie": "loomy_web_session=test-cookie"}
_422 = b'{"error":{"code":"loomy_validation_error","message":"upstream rejected request"}}'
_BUSINESS_200 = (b'{"code":"100003","desc":"\xe8\xaf\xa5\xe6\xa8\xa1\xe5\x9e\x8b'
                 b'\xe4\xb8\x8d\xe5\x9c\xa8\xe6\x82\xa8\xe7\x9a\x84\xe5\x8f\xaf'
                 b'\xe7\x94\xa8\xe8\x8c\x83\xe5\x9b\xb4\xe5\x86\x85"}')
_JSON_OK = (b'{"id":"c1","object":"chat.completion","model":"m",'
            b'"choices":[{"index":0,"message":{"role":"assistant","content":"REAL"},'
            b'"finish_reason":"stop"}]}')


class _StubRelay:
    def pool_ref(self):
        return self

    def health(self):
        return (5, 10)


def _cfg(aliases):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test-key",
        "aliases": aliases,
        "providers": {
            "trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
            "relay": {"enabled": True, "state_file": ""},
            "loomy": {"enabled": True},
        },
        "pool": {"selection_mode": "priority"},
    }).encode()
    return prod_config.load_prod_config(raw)


def _cool(now=None):
    return codearts_cooldown.CodeArtsCooldown(now_fn=now or (lambda: _T0))


def _response(status, body):
    return relay.Response(status, body, _TR)


def _dispatcher(aliases, loomy_resp, *, cool=None, trae_resp=None, account=_ACCOUNT):
    lm_transport = relay.FakeTransport([_response(*loomy_resp)] if loomy_resp else [])
    lm_client = loomy_client.LoomyClient(lm_transport)
    tr = relay.FakeTransport([_response(*trae_resp)] if trae_resp else [])
    d = prod_dispatch.ProviderDispatcher(
        _cfg(aliases), tr, _StubRelay(),
        loomy_client=lm_client, loomy_loader=lambda: account,
        loomy_cool=cool)
    return d, lm_transport


# ---------------------------------------------------------------- 纯函数：过滤语义 ----------------------------------------------------------------
def test_v1_filter_skips_loomy_while_cooling():
    """冷却中的 loomy 被跳过，且不改入参、不误伤其它 provider。"""
    cool = _cool()
    cool.note_rate_limit()
    cands = ["loomy", "trae", "codearts"]
    out = prod_dispatch.filter_cooldown_providers(cands, cool, "loomy")
    assert out == ["trae", "codearts"]
    assert cands == ["loomy", "trae", "codearts"]
    # 另一家要用自己的实例：同一实例当然两家都冷却，验证的是「独立实例互不干扰」
    other = _cool()
    assert prod_dispatch.filter_cooldown_providers(cands, other, "codearts") == cands


def test_v2_filter_unique_loomy_passthrough():
    """loomy 是唯一候选时放行——宁可再试一次，也不制造「无可用 provider」硬故障。"""
    cool = _cool()
    cool.note_rate_limit()
    assert prod_dispatch.filter_cooldown_providers(["loomy"], cool, "loomy") == ["loomy"]
    assert prod_dispatch.filter_cooldown_providers([], cool, "loomy") == []


# ---------------------------------------------------------------- dispatch 接线 ----------------------------------------------------------------
def test_v3_loomy_422_marks_cooldown():
    """首次 422 → 打冷却窗口（streak=1），本请求仍回放原失败。"""
    aliases = {"k": {"providers": ["loomy"], "model": "m"}}
    cool = _cool()
    d, transport = _dispatcher(aliases, (422, _422), cool=cool)
    out = d.dispatch(_BODY, "application/json", "k", aliases["k"])
    assert out.status == 422
    assert out.cls == failclass.TRANSIENT
    assert cool.cooling() is True
    assert cool.snapshot()["streak"] == 1
    assert len(transport.calls) == 1


def test_v4_cooling_skips_loomy_zero_upstream_call():
    """窗口内跳过 loomy：上游零调用（省掉每次约 2s 白等），下一候选接住。"""
    aliases = {"k": {"providers": ["loomy", "trae"], "model": "m"}}
    cool = _cool()
    cool.note_rate_limit()
    d, lm_transport = _dispatcher(aliases, (422, _422), cool=cool,
                                  trae_resp=(200, _JSON_OK))
    out = d.dispatch(_BODY, "application/json", "k", aliases["k"])
    assert out.provider == "trae" and out.ok is True
    assert lm_transport.calls == [], "冷却中的 loomy 仍被上游调用，白等未消除"
    assert [a["provider"] for a in out.attempts] == ["trae"]


def test_v5_business_200_error_marks_cooldown():
    """2xx 裸 JSON 100003（模型不在可用范围）也要触发冷却，不能因外壳 200 放过。"""
    aliases = {"k": {"providers": ["loomy"], "model": "m"}}
    cool = _cool()
    d, _ = _dispatcher(aliases, (200, _BUSINESS_200), cool=cool)
    out = d.dispatch(_BODY, "application/json", "k", aliases["k"])
    assert out.cls == failclass.MODEL_UNAVAILABLE
    assert out.status == 502
    assert cool.cooling() is True


def test_v6_success_clears_streak_but_keeps_window():
    """loomy 成功 → 清 streak，但不清窗口（避免兜底成功把仍病态的路由重新放行）。"""
    aliases = {"k": {"providers": ["loomy"], "model": "m"}}
    cool = _cool()
    cool.note_rate_limit()
    cool._until = _T0 - timedelta(seconds=1)  # 窗口过期以便本次真调用成功
    d, _ = _dispatcher(aliases, (200, _JSON_OK), cool=cool)
    out = d.dispatch(_BODY, "application/json", "k", aliases["k"])
    assert out.ok is True
    assert cool.snapshot()["streak"] == 0


def test_v7_expired_cooldown_probes_once():
    """窗口到期自动放行一次探测；再次失败重新打窗口（新一轮 streak 从 1 起）。

    与 CodeArtsCooldown 同款语义：streak 只在**窗口内**再次 note 时累加；窗口
    过期后的探测属于新一轮，不被无限退避惩罚（稳定失败固定 60s 探测一次）。
    """
    aliases = {"k": {"providers": ["loomy", "trae"], "model": "m"}}
    cool = _cool()
    cool.note_rate_limit()
    cool._until = _T0 - timedelta(seconds=1)
    d, lm_transport = _dispatcher(aliases, (422, _422), cool=cool,
                                  trae_resp=(200, _JSON_OK))
    out = d.dispatch(_BODY, "application/json", "k", aliases["k"])
    assert len(lm_transport.calls) == 1, "到期后应自动探测一次"
    assert out.provider == "trae"
    assert cool.cooling() is True, "探测仍失败应重新打窗口"
    assert cool.snapshot()["streak"] == 1, "窗口过期后的探测属新一轮，streak 从 1 起"


def test_v8_non_loomy_failure_does_not_mark_loomy_cooldown():
    """非 loomy（trae）失败不触发 loomy 冷却闸。"""
    aliases = {"k": {"providers": ["trae"], "model": "m"}}
    cool = _cool()
    tr = relay.FakeTransport([_response(429, b'{"error":{"code":"rate_limit_exceeded"}}')])
    d = prod_dispatch.ProviderDispatcher(_cfg(aliases), tr, _StubRelay(),
                                         loomy_cool=cool)
    d.dispatch(_BODY, "application/json", "k", aliases["k"])
    assert cool.cooling() is False
    assert cool.snapshot()["streak"] == 0


def test_v9_no_gate_zero_behavior_change():
    """未注入 loomy 冷却闸（None）：loomy 仍被尝试，行为零跳变。"""
    aliases = {"k": {"providers": ["loomy"], "model": "m"}}
    d, transport = _dispatcher(aliases, (422, _422), cool=None)
    out = d.dispatch(_BODY, "application/json", "k", aliases["k"])
    assert out.status == 422
    assert len(transport.calls) == 1


def test_v10_loomy_and_codearts_gates_are_independent():
    """两家的冷却状态互不干扰：loomy 失败不得让 codearts 被跳过。"""
    aliases = {"k": {"providers": ["codearts", "loomy"], "model": "m"}}
    lc = _cool()
    cc = _cool()
    lm_transport = relay.FakeTransport([_response(422, _422)])
    from python_migration.unified_api import codearts_client
    ca_client = codearts_client.CodeArtsClient(relay.FakeTransport([]))
    d = prod_dispatch.ProviderDispatcher(
        _cfg(aliases), relay.FakeTransport([]), _StubRelay(),
        loomy_client=loomy_client.LoomyClient(lm_transport),
        loomy_loader=lambda: _ACCOUNT, loomy_cool=lc,
        codearts_client=ca_client, codearts_account={"access_key_id": "AK"},
        codearts_cool=cc)
    d.dispatch(_BODY, "application/json", "k", aliases["k"])
    assert lc.cooling() is True
    assert cc.cooling() is False
    assert cc.snapshot()["streak"] == 0


def test_v11_prod_gateway_injects_loomy_cool():
    """生产装配必须注入跨请求存活的 loomy 冷却闸（否则窗口永远不生效）。"""
    import inspect
    sig = inspect.signature(prod_dispatch.ProviderDispatcher.__init__)
    assert "loomy_cool" in sig.parameters, "ProviderDispatcher 缺少 loomy_cool 注入缝"
    src = (Path(_ROOT) / "python_migration/unified_api/prod_gateway.py").read_text(encoding="utf-8")
    assert "loomy_cool=" in src, "prod_gateway 未注入 loomy 冷却闸"
    # 扫描 build_prod_app 实参表，确认默认构造（括号配对，防跨函数误匹配）
    fn = src.index("def build_prod_app(")
    depth = 0
    end = fn
    for i in range(src.index("(", fn), len(src)):
        if src[i] == "(":
            depth += 1
        elif src[i] == ")":
            depth -= 1
            if depth == 0:
                end = i
                break
    header = src[fn:end]
    assert "loomy_cool" in header, "build_prod_app 缺少 loomy_cool 注入缝"
    # 实参表必须默认构造实例（不是恒传 None），否则真机永远不生效。
    # 2026-12-10 构造形态更新：base_seconds=600（60s 在 ~110s 请求间隔下退避永不
    # 升级，每轮「到期探测一次」再失败；600s 起步让指数退避真正生效）。
    pos = src.rindex("loomy_cool=")
    assert "CodeArtsCooldown(base_seconds=600)" in src[pos:pos + 240], \
        "build_prod_app 未默认构造 loomy 冷却实例（须 base_seconds=600），真机恒不生效"
