"""2xx 裸 JSON 错误体 failover 回归（2026-12-09 loomy 100003 形态）。

现场：loomy 接棒后返回 HTTP 200 +
``{"code":"100003","desc":"该模型不在您的可用范围内","trace_id":"...","data":{}}``。
该体无 ``data:`` 帧、无 ``error`` 对象、无 ``choices``——旧的 classify_sse_error
只扫 SSE 帧，dispatch 复检漏判，loomy 仍被当成功胜出，用户看到假成功。

本文件锁死：
1. failclass.classify_2xx_error 统一入口：先扫 SSE 内嵌 error，再扫裸 JSON 错误
   envelope（code 非成功码 + desc/message/error_msg、success:false、error 对象）；
2. 正常 chat 响应（非空 choices）、成功码 envelope（code=0/"0"/"200"/"ok"）、
   仅 data:{}/仅 trace_id 一律 OK（防误切；
3. dispatch 复检经统一入口覆盖裸 JSON：loomy 100003 → 归一 502 + 切下一家；
4. 端到端 superseded 流水落 model_unavailable。

变异反证（QA 手工）：
- classify_2xx_error 恒返回 OK → 分类用例与切换用例变红；
- dispatch 仍直调 classify_sse_error（不走统一入口）→ 裸 JSON 用例变红；
- 把「仅 data:{}」判成错误 → 防误切用例变红。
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
_JSON_100003 = json.dumps({
    "code": "100003", "desc": "该模型不在您的可用范围内",
    "trace_id": "80ec19e7098d707ef9984bc57397101b", "data": {},
}, ensure_ascii=False).encode()
_JSON_OK = (b'{"id":"c1","object":"chat.completion","model":"kimi-real",'
            b'"choices":[{"index":0,"message":{"role":"assistant","content":"REAL"},'
            b'"finish_reason":"stop"}],"usage":{"total_tokens":12}}')
_RAW = b'{"model":"kimi-k3","messages":[{"role":"user","content":"hi"}]}'


def _cfg(aliases):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test-key",
        "aliases": aliases,
        "providers": {
            "trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
            "relay": {"enabled": True, "state_file": ""},
        },
        "pool": {"selection_mode": "priority"},
    }).encode()
    return prod_config.load_prod_config(raw)


def _aliases():
    return {"kimi-k3": {"providers": ["loomy", "trae"], "model": "kimi-real"}}


class _StubRelay:
    def pool_ref(self):
        return self

    def health(self):
        return (5, 10)


def _loomy_loader():
    return {"cookie": "loomy_web_session=abc", "name": "local"}


def _dispatch(*, loomy_resps, trae_resps):
    tr = relay.FakeTransport(trae_resps)
    lt = relay.FakeTransport(loomy_resps)
    stub = _StubRelay()
    d = prod_dispatch.ProviderDispatcher(
        _cfg(_aliases()), tr, stub,
        loomy_client=loomy_client.LoomyClient(lt), loomy_loader=_loomy_loader)
    return d.dispatch(_RAW, "application/json", "kimi-k3", _aliases()["kimi-k3"])


def _chain(tmp_path, *, loomy_resps, trae_resps):
    path = tmp_path / "activity.jsonl"
    act = ActivityLog(path)
    tr = relay.FakeTransport(trae_resps)
    lt = relay.FakeTransport(loomy_resps)
    stub = _StubRelay()
    d = prod_dispatch.ProviderDispatcher(
        _cfg(_aliases()), tr, stub,
        loomy_client=loomy_client.LoomyClient(lt), loomy_loader=_loomy_loader)
    result = chat_core.chain_execute(d, stub, act, _RAW, "application/json", "kimi-k3", False)
    result.record(result.status)
    rows = [json.loads(x) for x in path.read_bytes().decode("utf-8").splitlines()]
    return result, rows


# ---------------------------------------------------------------- 分类层：裸 JSON 错误体 ----------------------------------------------------------------
def test_classify_2xx_json_100003_model_unavailable():
    cls = failclass.classify_2xx_error(_JSON_100003)
    assert cls == failclass.MODEL_UNAVAILABLE
    assert failclass.retryable(cls) is True


def test_classify_2xx_json_success_envelopes_ok():
    # 正常 chat 响应（非空 choices）绝不误切。
    assert failclass.classify_2xx_error(_JSON_OK) == failclass.OK
    # 成功码 envelope（code=0/"0"/"200"/"ok"）不误切。
    for body in (b'{"code":0,"data":{"x":1}}', b'{"code":"0","data":{}}',
                 b'{"code":"200","data":{}}', b'{"code":"ok","data":{}}',
                 b'{"code":"SUCCESS","data":{}}'):
        assert failclass.classify_2xx_error(body) == failclass.OK, body
    # 仅 data:{} / 仅 trace_id：无错误信号，不误切。
    assert failclass.classify_2xx_error(b'{"data":{}}') == failclass.OK
    assert failclass.classify_2xx_error(b'{"trace_id":"x","data":{}}') == failclass.OK
    assert failclass.classify_2xx_error(b"") == failclass.OK


def test_classify_2xx_json_error_signals():
    # success:false + 额度文本 → QUOTA
    assert failclass.classify_2xx_error(
        b'{"success":false,"desc":"no credit left","data":{}}') == failclass.QUOTA
    # error 对象（非 SSE 帧）走同款分类
    assert failclass.classify_2xx_error(
        b'{"error":{"code":"invalid_api_key","message":"bad key"}}') == failclass.AUTH
    # code 非成功码 + message → 按文本，未知兜底 TRANSIENT（可切）
    assert failclass.classify_2xx_error(
        b'{"code":"E5001","message":"upstream hiccup"}') == failclass.TRANSIENT


def test_classify_2xx_error_still_handles_sse_frames():
    # 统一入口必须保留 SSE 内嵌 error 帧能力（不改既有 8 项语义）。
    sse = (b'data: {"error":{"message":"Trae upstream error 4008: '
           b'Your requests have exceeded the quota.","type":"api_error"}}\n\n'
           b'data: [DONE]\n\n')
    assert failclass.classify_2xx_error(sse) == failclass.QUOTA


# ---------------------------------------------------------------- 分发层：裸 JSON 触发切换 ----------------------------------------------------------------
def test_dispatch_loomy_json_100003_switches_to_next():
    out = _dispatch(loomy_resps=[relay.Response(200, _JSON_100003, _TR)],
                    trae_resps=[relay.Response(200, _JSON_OK, _TR)])
    assert out.provider == "trae"           # 真切到下一家
    assert out.ok is True and out.status == 200
    assert [a["provider"] for a in out.attempts] == ["loomy", "trae"]
    assert out.attempts[0]["status"] == 502
    assert out.attempts[0]["cls"] == failclass.MODEL_UNAVAILABLE


def test_dispatch_all_json_100003_never_returns_200():
    out = _dispatch(loomy_resps=[relay.Response(200, _JSON_100003, _TR)],
                    trae_resps=[relay.Response(200, _JSON_100003, _TR)])
    assert out.ok is False
    assert out.status == 502
    assert out.cls == failclass.MODEL_UNAVAILABLE
    assert [a["provider"] for a in out.attempts] == ["loomy", "trae"]


def test_dispatch_normal_json_200_no_switch():
    out = _dispatch(loomy_resps=[relay.Response(200, _JSON_OK, _TR)],
                    trae_resps=[relay.Response(200, _JSON_OK, _TR)])
    assert out.provider == "loomy"          # 正常 200 不误切
    assert out.ok is True and out.status == 200
    assert len(out.attempts) == 1


# ---------------------------------------------------------------- 端到端：superseded 流水 ----------------------------------------------------------------
def test_superseded_line_for_json_100003(tmp_path):
    result, rows = _chain(
        tmp_path,
        loomy_resps=[relay.Response(200, _JSON_100003, _TR)],
        trae_resps=[relay.Response(200, _JSON_OK, _TR)])
    assert result.kind == "success" and result.status == 200
    assert len(rows) == 2
    assert rows[0]["provider"] == "loomy"
    assert rows[0]["status"] == 502
    assert rows[0]["superseded"] is True
    assert rows[0]["failclass"] == failclass.MODEL_UNAVAILABLE
    assert rows[1]["provider"] == "trae" and "superseded" not in rows[1]
