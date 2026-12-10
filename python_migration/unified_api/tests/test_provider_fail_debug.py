"""失败响应 body 摘要取证判据（2026-12-10，切换风暴诊断）。

现场：17:25 起每 ~110s 一轮 codearts 400(rate_limit) → loomy 422(transient) →
workbuddy 200。loomy 冷却闸打窗生效但 base 60s 在 110s 请求间隔下退避永不升级；
且两家的真实拒绝语义只有 body 能回答——failclass 只给分类，直接出站穷尽
8 种变体（白名单/会话/并发/大小/stream/多轮/tools）全 200 无法复现。

本文件锁定：
- 失败尝试必须在 dispatch 现场以 logging.warning 落 body 摘要（uvicorn stderr →
  prod-launch 追加 .design 正式日志），成功/未接线不打；
- body 缺失（None/b""）不炸、诊断旁路异常吞掉绝不进响应路径；
- prod_gateway 默认构造的 loomy 冷却闸 base=600s（装配锚，test_v11 同风格），
  算法类参数语义真跑验证（600s 起步的窗口）。

变异反证（QA 手工）：
- 删 dispatch 的 _LOG.warning 块 → V1/V2 红；
- warning 抛异常外泄（去掉 try/except）→ V3 红；
- gateway 槛造回 base_seconds 缺省 → V4 源码锚红。
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import pytest  # noqa: E402

from python_migration.unified_api import (  # noqa: E402
    codearts_cooldown, failclass, loomy_client, prod_config, prod_dispatch, relay,
)

_UTC = timezone.utc
_T0 = datetime(2026, 12, 10, 17, 0, tzinfo=_UTC)
_TR = {"Content-Type": ["application/json"]}
_BODY = (b'{"model":"deepseek-v4.1-flash-1017","messages":'
         b'[{"role":"user","content":"hi"}]}')
_ACCOUNT = {"name": "local", "cookie": "loomy_web_session=test-cookie"}
_422 = b'{"code":"100003","desc":"upstream rejected"}'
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
        },
    })
    return prod_config.load_prod_config(raw.encode())


def _response(status, body):
    return relay.Response(status, body, _TR)


def _dispatcher(aliases, loomy_resp, *, trae_resp=None, account=_ACCOUNT):
    lm_transport = relay.FakeTransport([_response(*loomy_resp)] if loomy_resp else [])
    lm_client = loomy_client.LoomyClient(lm_transport)
    tr = relay.FakeTransport([_response(*trae_resp)] if trae_resp else [])
    d = prod_dispatch.ProviderDispatcher(
        _cfg(aliases), tr, _StubRelay(),
        loomy_client=lm_client, loomy_loader=lambda: account)
    return d, lm_transport


# ---------------------------------------------------------------- V1 失败必落 body 摘要 ----------------------------------------------------------------
def test_v1_fail_attempt_logs_body_summary(caplog):
    """loomy 422 尝试 → warning 一条，含 provider/status/cls/body 摘要。"""
    aliases = {"k": {"providers": ["loomy"], "model": "m"}}
    d, _ = _dispatcher(aliases, (422, _422))
    with caplog.at_level(logging.WARNING, logger="python_migration.unified_api.prod_dispatch"):
        out = d.dispatch(_BODY, "application/json", "k", aliases["k"])
    assert out.status == 422
    hits = [r for r in caplog.records if "provider-fail" in r.getMessage()]
    assert len(hits) == 1, f"期望恰好一条 provider-fail，实际 {len(hits)}"
    msg = hits[0].getMessage()
    assert "loomy" in msg and "status=422" in msg
    assert "transient" in msg, "cls 应出现在摘要里"
    assert "upstream rejected" in msg, "body 原文（前 400 字节）必须落进摘要"


def test_v2_success_and_unwired_do_not_log(caplog):
    """200 成功 / 未接线（loomy_loader=None）→ 零 provider-fail 记录。"""
    aliases_ok = {"k": {"providers": ["loomy"], "model": "m"}}
    d, _ = _dispatcher(aliases_ok, (200, _JSON_OK))
    with caplog.at_level(logging.WARNING, logger="python_migration.unified_api.prod_dispatch"):
        out = d.dispatch(_BODY, "application/json", "k", aliases_ok["k"])
    assert out.status == 200
    assert not [r for r in caplog.records if "provider-fail" in r.getMessage()]

    aliases_none = {"k": {"providers": ["loomy", "trae"], "model": "m"}}
    d2, trae_transport = _dispatcher(aliases_none, (422, _422), trae_resp=(200, _JSON_OK))
    d2.loomy_loader = None  # 未接线：不尝试不落行（Go Chat==nil）
    with caplog.at_level(logging.WARNING, logger="python_migration.unified_api.prod_dispatch"):
        out2 = d2.dispatch(_BODY, "application/json", "k", aliases_none["k"])
    assert out2.status == 200 and out2.provider == "trae"
    assert not [r for r in caplog.records if "provider-fail" in r.getMessage()]


def test_v3_empty_body_never_breaks_response():
    """body 缺失（None/b""）时诊断旁路不得炸响应——异常吞掉。"""
    aliases = {"k": {"providers": ["loomy"], "model": "m"}}
    # FakeTransport 给 None body 的 422：构造 Response(status, None, _TR)
    lm_transport = relay.FakeTransport([relay.Response(422, None, _TR)])
    lm_client = loomy_client.LoomyClient(lm_transport)
    tr = relay.FakeTransport([])
    d = prod_dispatch.ProviderDispatcher(
        _cfg(aliases), tr, _StubRelay(),
        loomy_client=lm_client, loomy_loader=lambda: _ACCOUNT)
    out = d.dispatch(_BODY, "application/json", "k", aliases["k"])
    assert out.status == 422, "诊断旁路吞异常后，失败回放语义零变形"


# ---------------------------------------------------------------- V4/V5 loomy 冷却闸 base=600 ----------------------------------------------------------------
def test_v4_gateway_defaults_loomy_cool_base_600():
    """prod_gateway 默认构造 loomy_cool 必须 base_seconds=600（装配锚）。"""
    src = (Path(_ROOT) / "python_migration/unified_api/prod_gateway.py").read_text(
        encoding="utf-8")
    pos = src.find("loomy_cool=(loomy_cool if loomy_cool is not None")
    assert pos >= 0, "prod_gateway 缺少 loomy_cool 默认构造块"
    block = src[pos:pos + 400]
    assert "base_seconds=600" in block, \
        "loomy 默认冷却闸必须是 600s 起步（60s 在 ~110s 请求间隔下退避永不升级）"


def test_v5_base_600_window_semantics():
    """base=600 的实例语义真跑：首窗 600s、窗口内重复触发指数升级、封顶 30m。"""
    cool = codearts_cooldown.CodeArtsCooldown(
        base_seconds=600, now_fn=lambda: _T0)
    secs = cool.note_rate_limit()
    assert secs == 600, "首窗必须 600s 起步（非算法默认 60s）"
    assert cool.cooling(_T0 + timedelta(seconds=599)) is True
    assert cool.cooling(_T0 + timedelta(seconds=601)) is False
    # 窗口内再触发 → streak=2 → 1200s
    secs2 = cool.note_rate_limit(_T0 + timedelta(seconds=10))
    assert secs2 == 1200, "窗口内重复失败必须指数升级"
    # streak 推到封顶：2^10 × 600 > 1800 → 封顶 30m
    secs3 = cool.note_rate_limit(_T0 + timedelta(seconds=20))
    assert secs3 == 1800, "退避封顶 30m（Go codeartsCoolMax 逐字语义）"


# ---------------------------------------------------------------- V6 限流响应头抓取 ----------------------------------------------------------------
def test_v6_fail_logs_ratelimit_headers(caplog):
    """失败响应携带 retry-after/x-ratelimit-* 时，摘要必须同步落头值
    （业界治本前提：new-api #7660 / LiteLLM 均以解析上游重置时间为核心）。"""
    aliases = {"k": {"providers": ["loomy"], "model": "m"}}
    rl_headers = {"Content-Type": ["application/json"],
                  "Retry-After": ["120"],
                  "X-RateLimit-Reset-After": ["3600"],
                  "X-RateLimit-Remaining": ["0"]}
    lm_transport = relay.FakeTransport(
        [relay.Response(422, _422, rl_headers)])
    lm_client = loomy_client.LoomyClient(lm_transport)
    tr = relay.FakeTransport([])
    d = prod_dispatch.ProviderDispatcher(
        _cfg(aliases), tr, _StubRelay(),
        loomy_client=lm_client, loomy_loader=lambda: _ACCOUNT)
    with caplog.at_level(logging.WARNING, logger="python_migration.unified_api.prod_dispatch"):
        out = d.dispatch(_BODY, "application/json", "k", aliases["k"])
    assert out.status == 422
    hits = [r for r in caplog.records if "provider-fail" in r.getMessage()]
    assert len(hits) == 1
    msg = hits[0].getMessage()
    assert "ratelimit=" in msg, "摘要必须含 ratelimit= 段"
    rl_part = msg.split("ratelimit=", 1)[1].split(" body=", 1)[0]
    rl = json.loads(rl_part)
    assert rl.get("Retry-After") == "120", "retry-after 头值必须原样落摘要"
    assert rl.get("X-RateLimit-Reset-After") == "3600"
    assert rl.get("X-RateLimit-Remaining") == "0"
    assert "X-Custom-Unrelated" not in rl, "非限流头不采集"


def test_v6b_fail_without_ratelimit_headers_logs_dash(caplog):
    """失败响应无任何限流头 → ratelimit=- 占位，摘要不炸、body 照常落。"""
    aliases = {"k": {"providers": ["loomy"], "model": "m"}}
    d, _ = _dispatcher(aliases, (422, _422))
    with caplog.at_level(logging.WARNING, logger="python_migration.unified_api.prod_dispatch"):
        out = d.dispatch(_BODY, "application/json", "k", aliases["k"])
    assert out.status == 422
    msg = [r for r in caplog.records if "provider-fail" in r.getMessage()][0].getMessage()
    assert "ratelimit=- body=" in msg, "无限流头时占位符必须是 -"
