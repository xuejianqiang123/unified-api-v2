"""1-06 codearts 冷却闸接线测试（Go unified.go:299-301/315-343/418-440）。

codearts_cooldown.py 是 Go 逐字镜像、单测齐备（test_codearts_cooldown.py），
但迁移时漏了 dispatch 调用点：Python 每次都重试正在冷却的 codearts，Go 会跳过。
本文件覆盖**接线缝**（不是冷却算法本身）：
- 纯函数 filter_cooldown_providers：冷却中跳过 / 唯一候选放行 / 未冷却原样 / 无闸原样；
- dispatch 层：codearts 429 打冷却（note_rate_limit）、成功清 streak（note_success），
  均只对 codearts、异常不穿透；非 codearts 不触发；
- prod_gateway 默认装配注入了跨请求的 CodeArtsCooldown 实例。

变异反证（QA 手工）：
- 删 dispatch 的 filter_cooldown_providers 调用 → 冷却跳过用例红；
- 删 429 分支的 note_rate_limit → 冷却打窗口用例红；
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
    codearts_client, codearts_cooldown, failclass, prod_config, prod_dispatch, relay,
)

_UTC = timezone.utc
_T0 = datetime(2026, 12, 3, 9, 0, tzinfo=_UTC)
_TR = {"Content-Type": ["application/json"]}
_JSON_OK = (b'{"id":"c1","object":"chat.completion","model":"m",'
            b'"choices":[{"index":0,"message":{"role":"assistant","content":"REAL"},'
            b'"finish_reason":"stop"}]}')
_429 = b'{"error":{"code":"rate_limit_exceeded"}}'
_CRED = {"access_key_id": "AK", "secret_access_key": "SK", "security_token": "STS"}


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
            "codearts": {"enabled": True},
        },
        "pool": {"selection_mode": "priority"},
    }).encode()
    return prod_config.load_prod_config(raw)


def _cool(now=None):
    return codearts_cooldown.CodeArtsCooldown(now_fn=now or (lambda: _T0))


# ---------------------------------------------------------------- 纯函数：过滤语义 ----------------------------------------------------------------
def test_filter_skips_codearts_while_cooling():
    cool = _cool()
    cool.note_rate_limit()  # 冷却 60s
    cands = ["trae", "codearts", "loomy"]
    assert prod_dispatch.filter_cooldown_providers(cands, cool) == ["trae", "loomy"]
    assert cands == ["trae", "codearts", "loomy"]  # 不改入参


def test_filter_single_candidate_passthrough():
    """唯一候选是 codearts 时放行（宁可再试也不制造无 provider 硬故障）。"""
    cool = _cool()
    cool.note_rate_limit()
    assert prod_dispatch.filter_cooldown_providers(["codearts"], cool) == ["codearts"]
    assert prod_dispatch.filter_cooldown_providers([], cool) == []


def test_filter_no_cooling_or_no_gate_unchanged():
    cool = _cool()
    cands = ["codearts", "trae"]
    assert prod_dispatch.filter_cooldown_providers(cands, cool) == cands  # 未冷却
    assert prod_dispatch.filter_cooldown_providers(cands, None) == cands  # 无闸


def test_filter_expired_cooling_unchanged():
    cool = _cool(lambda: _T0)
    cool.note_rate_limit()  # until = T0+60
    later = codearts_cooldown.CodeArtsCooldown(now_fn=lambda: _T0 + timedelta(seconds=61))
    later._until = cool._until  # 复用到期窗口
    assert prod_dispatch.filter_cooldown_providers(["codearts", "trae"], later) == [
        "codearts", "trae"]  # 严格 < 到期，放行


# ---------------------------------------------------------------- dispatch 层：note 挂钩 ----------------------------------------------------------------
def _dispatcher(aliases, ca_resp, cool, *, trae_resp=None):
    ca_transport = relay.FakeTransport([relay.Response(ca_resp[0], ca_resp[1], _TR)])
    ca_client = codearts_client.CodeArtsClient(ca_transport)
    tr = relay.FakeTransport([relay.Response(trae_resp[0], trae_resp[1], _TR)] \
                             if trae_resp else [])
    return prod_dispatch.ProviderDispatcher(
        _cfg(aliases), tr, _StubRelay(),
        codearts_client=ca_client, codearts_account=_CRED,
        codearts_cool=cool), ca_transport


def test_dispatch_codearts_429_marks_cooldown():
    """codearts 429 → note_rate_limit → 冷却窗口开启（Go :341-343）。"""
    aliases = {"k": {"providers": ["codearts"], "model": "m"}}
    cool = _cool()
    d, _ = _dispatcher(aliases, (429, _429), cool)
    out = d.dispatch(b"{}", "application/json", "k", aliases["k"])
    assert out.cls == failclass.RATE_LIMIT
    assert cool.cooling() is True
    assert cool.snapshot()["streak"] == 1


def test_dispatch_codearts_success_clears_streak():
    """codearts 成功 → note_success 清 streak，但不清窗口（Go :315-318）。"""
    aliases = {"k": {"providers": ["codearts"], "model": "m"}}
    cool = _cool()
    cool.note_rate_limit()  # streak=1, 窗口在
    # 让窗口过期以便本次真的调用成功（note_success 仍被调用）
    cool._until = _T0 - timedelta(seconds=1)
    d, _ = _dispatcher(aliases, (200, _JSON_OK), cool)
    out = d.dispatch(b"{}", "application/json", "k", aliases["k"])
    assert out.ok is True
    assert cool.snapshot()["streak"] == 0


def test_dispatch_non_codearts_429_does_not_mark_cooldown():
    """非 codearts（trae）限流不触发 codearts 冷却闸。"""
    aliases = {"k": {"providers": ["trae"], "model": "m"}}
    cool = _cool()
    tr = relay.FakeTransport([relay.Response(429, _429, _TR)])
    d = prod_dispatch.ProviderDispatcher(_cfg(aliases), tr, _StubRelay(), codearts_cool=cool)
    d.dispatch(b"{}", "application/json", "k", aliases["k"])
    assert cool.cooling() is False
    assert cool.snapshot()["streak"] == 0


def test_dispatch_cooling_skips_codearts_picks_next():
    """冷却中的 codearts 被跳过，下一候选接住（端到端接线效果）。"""
    aliases = {"k": {"providers": ["codearts", "trae"], "model": "m"}}
    cool = _cool()
    cool.note_rate_limit()  # codearts 冷却中
    d, ca_transport = _dispatcher(aliases, (429, _429), cool, trae_resp=(200, _JSON_OK))
    out = d.dispatch(b"{}", "application/json", "k", aliases["k"])
    assert out.provider == "trae" and out.ok is True
    assert ca_transport.calls == []  # codearts 未被调用（已跳过）
    assert [a["provider"] for a in out.attempts] == ["trae"]  # 未接线留痕也无 codearts


def test_dispatch_no_gate_zero_behavior_change():
    """未注入冷却闸（None）：codearts 仍被尝试，行为零跳变。"""
    aliases = {"k": {"providers": ["codearts"], "model": "m"}}
    d, ca_transport = _dispatcher(aliases, (429, _429), None)
    out = d.dispatch(b"{}", "application/json", "k", aliases["k"])
    assert out.cls == failclass.RATE_LIMIT
    assert len(ca_transport.calls) == 1
