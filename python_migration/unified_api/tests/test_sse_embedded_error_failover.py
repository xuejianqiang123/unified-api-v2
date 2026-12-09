"""2xx 内嵌 error 帧的 failover 回归（2026-12-09 积分耗尽不切换缺陷）。

现场根因：trae 上游把「积分耗尽」包成 HTTP 200 + SSE error 帧
``data: {"error":{"message":"Trae upstream error 4008: Your requests have exceeded the quota.","type":"api_error"}}``。
分发层旧判据 ``cls = OK if 2xx and body.strip()`` 把它当成功 → ``if outcome.ok: return``
立即返回，codearts/loomy/workbuddy/doubao/relay 五家从未尝试；下游 wrap_success
再把它改判 empty_stream → 对外 502，用户只看到「空 SSE 流」，看不到积分耗尽，
也看不到任何自动切换。

本文件锁死三件事：
1. failclass.classify_sse_error 只认 data: 顶层 error 对象 → QUOTA/AUTH/RATE_LIMIT，
   正常帧与 [DONE] 一律 OK（不误切）；
2. dispatch 对 2xx 内嵌 error 帧统一复检、改写 cls/status 并触发切换，六家一致；
3. 全候选皆 2xx error 时对外状态归一为 502，绝不回 200（P0-2）。

变异反证（QA 手工）：
- 把 classify_sse_error 恒返回 OK → 用例 1/4/5 变红；
- 去掉 dispatch 复检 → 用例 4/5/7 变红；
- 复检只改 cls 不改 status → 用例 5 变红（200 假成功）；
- 复检漏同步 attempts[-1].cls → 用例 7 的 superseded failclass 变红。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import (  # noqa: E402
    chat_core, failclass, loomy_client, prod_config, prod_dispatch, relay,
)
from python_migration.unified_api.activity_log import ActivityLog  # noqa: E402

_TR = {"Content-Type": ["application/json"]}
_TR_SSE = {"Content-Type": ["text/event-stream"]}

# 现场抓取的 trae 4008 积分耗尽帧（原样字节，含 role-only 首帧 + [DONE]）
_QUOTA_SSE = (
    b'data: {"id": "", "object": "chat.completion.chunk", "created": 1796809576, '
    b'"model": "deepseek-v4.1-flash", "choices": [{"index": 0, "delta": {"content": ""}, '
    b'"finish_reason": null}]}\n\n'
    b'data: {"error": {"message": "Trae upstream error 4008: Your requests have exceeded '
    b'the quota.", "type": "api_error"}}\n\n'
    b'data: [DONE]\n\n'
)
_NORMAL_SSE = (
    b'data: {"choices":[{"delta":{"content":"REAL"}}]}\n\n'
    b'data: [DONE]\n\n'
)
_JSON_OK = (b'{"id":"c1","object":"chat.completion","model":"kimi-real",'
            b'"choices":[{"index":0,"message":{"role":"assistant","content":"REAL"},'
            b'"finish_reason":"stop"}],"usage":{"total_tokens":12}}')
_RAW = b'{"model":"kimi-k3","messages":[{"role":"user","content":"hi"}]}'


def _cfg(aliases, *, relay_enabled=True):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test-key",
        "aliases": aliases,
        "providers": {
            "trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
            "relay": {"enabled": relay_enabled, "state_file": ""},
        },
        "pool": {"selection_mode": "priority"},
    }).encode()
    return prod_config.load_prod_config(raw)


class _StubRelay:
    def __init__(self, healthy: int = 5) -> None:
        self.healthy = healthy

    def pool_ref(self):
        return self

    def health(self):
        return (self.healthy, 10)


def _loomy_loader():
    return {"cookie": "loomy_web_session=abc", "name": "local"}


def _dispatch(aliases, *, trae_resps, loomy_resps=None):
    tr = relay.FakeTransport(trae_resps)
    stub = _StubRelay()
    kw = {}
    if loomy_resps is not None:
        lt = relay.FakeTransport(loomy_resps)
        kw["loomy_client"] = loomy_client.LoomyClient(lt)
        kw["loomy_loader"] = _loomy_loader
    d = prod_dispatch.ProviderDispatcher(_cfg(aliases), tr, stub, **kw)
    return d.dispatch(_RAW, "application/json", "kimi-k3", aliases["kimi-k3"])


def _chain(tmp_path, aliases, *, trae_resps, loomy_resps, alias="kimi-k3"):
    path = tmp_path / "activity.jsonl"
    act = ActivityLog(path)
    tr = relay.FakeTransport(trae_resps)
    stub = _StubRelay()
    lt = relay.FakeTransport(loomy_resps)
    d = prod_dispatch.ProviderDispatcher(
        _cfg(aliases), tr, stub,
        loomy_client=loomy_client.LoomyClient(lt), loomy_loader=_loomy_loader)
    result = chat_core.chain_execute(d, stub, act, _RAW, "application/json", alias, False)
    result.record(result.status)
    rows = [json.loads(x) for x in path.read_bytes().decode("utf-8").splitlines()]
    return result, rows


def _aliases():
    return {"kimi-k3": {"providers": ["trae", "loomy"], "model": "kimi-real"}}


# ---------------------------------------------------------------- 分类层：只认 error 帧 ----------------------------------------------------------------
def test_classify_sse_error_quota_frame():
    assert failclass.classify_sse_error(_QUOTA_SSE) == failclass.QUOTA
    assert failclass.retryable(failclass.classify_sse_error(_QUOTA_SSE)) is True


def test_classify_sse_error_normal_frames_ok():
    assert failclass.classify_sse_error(_NORMAL_SSE) == failclass.OK
    assert failclass.classify_sse_error(b"data: [DONE]\n\n") == failclass.OK
    assert failclass.classify_sse_error(b"") == failclass.OK


def test_classify_sse_error_auth_rate_and_code():
    auth = b'data: {"error":{"message":"upstream unauthorized","code":"invalid_api_key"}}\n\n'
    rate = b'data: {"error":{"message":"too many requests"}}\n\n'
    code = b'data: {"error":{"code":"credits_exhausted","message":"no credit"}}\n\n'
    assert failclass.classify_sse_error(auth) == failclass.AUTH
    assert failclass.classify_sse_error(rate) == failclass.RATE_LIMIT
    assert failclass.classify_sse_error(code) == failclass.QUOTA


def test_classify_sse_error_ignores_nested_error_and_plain_text():
    # error 必须位于 data: 帧顶层对象；choices.delta 里的 error 文本不算失败。
    nested = (b'data: {"choices":[{"delta":{"content":"error: quota exceeded"}}]}\n\n'
              b'data: [DONE]\n\n')
    assert failclass.classify_sse_error(nested) == failclass.OK
    assert failclass.classify_sse_error(b"quota exceeded") == failclass.OK


# --- 2026-12-09 20:20 全量排查补漏：codearts 2xx 帧顶层 error_code/error_msg ---
# 受控探测真值：无效模型返回 HTTP 200 + data:{"text":"[DONE]","error_code":"TM.000010051","error_msg":"..."}
# 旧判据只认嵌套 error 对象 → 顶层码形态被当成功，不触发 failover。
def test_classify_sse_error_top_level_error_code():
    frame = (b'data: {"text":"[DONE]","error_code":"TM.000010051",'
             b'"error_msg":"no benefit package"}\n\n')
    cls = failclass.classify_sse_error(frame)
    assert cls != failclass.OK, cls
    assert cls == failclass.MODEL_UNAVAILABLE, cls  # TM.000010051 → model_not_enabled


def test_classify_2xx_error_top_level_error_code():
    frame = b'data: {"text":"[DONE]","error_code":"TM.000010051","error_msg":"no benefit"}\n\n'
    assert failclass.classify_2xx_error(frame) == failclass.MODEL_UNAVAILABLE


def test_classify_sse_error_normal_frame_with_error_code_field_ok():
    # 防误切：正常 chat 帧即使带 error_code 字段（若为空串）也不算失败。
    ok = b'data: {"choices":[{"delta":{"content":"REAL"}}],"error_code":""}\n\n'
    assert failclass.classify_sse_error(ok) == failclass.OK


# ---------------------------------------------------------------- 分发层：2xx error 触发切换 ----------------------------------------------------------------
def test_dispatch_2xx_quota_switches_to_next():
    out = _dispatch(_aliases(),
                    trae_resps=[relay.Response(200, _QUOTA_SSE, _TR_SSE)],
                    loomy_resps=[relay.Response(200, _JSON_OK, _TR)])
    assert out.provider == "loomy"          # 真切到下一家
    assert out.ok is True and out.status == 200
    assert [a["provider"] for a in out.attempts] == ["trae", "loomy"]
    assert out.attempts[0]["status"] == 502  # 对外状态归一（不回 200 假成功）
    assert out.attempts[0]["cls"] == failclass.QUOTA


def test_dispatch_all_2xx_quota_never_returns_200():
    out = _dispatch(_aliases(),
                    trae_resps=[relay.Response(200, _QUOTA_SSE, _TR_SSE)],
                    loomy_resps=[relay.Response(200, _QUOTA_SSE, _TR_SSE)])
    assert out.ok is False
    assert out.status != 200                # P0-2：绝不回 200 空/假载荷
    assert out.status == 502
    assert out.cls == failclass.QUOTA
    assert [a["provider"] for a in out.attempts] == ["trae", "loomy"]


def test_dispatch_normal_200_no_switch():
    out = _dispatch(_aliases(),
                    trae_resps=[relay.Response(200, _NORMAL_SSE, _TR_SSE)],
                    loomy_resps=[relay.Response(200, _JSON_OK, _TR)])
    assert out.provider == "trae"           # 正常 200 不误切
    assert out.ok is True and out.status == 200
    assert len(out.attempts) == 1


# ---------------------------------------------------------------- 端到端：superseded 流水 ----------------------------------------------------------------
def test_superseded_line_for_2xx_quota(tmp_path):
    result, rows = _chain(
        tmp_path, _aliases(),
        trae_resps=[relay.Response(200, _QUOTA_SSE, _TR_SSE)],
        loomy_resps=[relay.Response(200, _JSON_OK, _TR)])
    assert result.kind == "success" and result.status == 200
    assert len(rows) == 2
    assert rows[0]["provider"] == "trae"
    assert rows[0]["status"] == 502
    assert rows[0]["superseded"] is True
    assert rows[0]["failclass"] == failclass.QUOTA
    assert rows[1]["provider"] == "loomy" and "superseded" not in rows[1]
