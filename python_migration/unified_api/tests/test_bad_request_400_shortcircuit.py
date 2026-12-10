"""明确参数错(400)短路 failover 判据（2026-12-09 用户显式改判据授权）。

背景：19:25–19:26 八批失败中 codearts 400 被判 transient，逐级切 5 家全败——
同一 fingerprint 的请求内容错，换哪家都一样。用户要求「明确的参数错(400)
短路 failover，减少无效调用」。

本文件锁死判据边界（只收窄，不扩大）：
1. HTTP 400 + 明确参数错形态 → BAD_REQUEST（retryable=False，短路）：
   a. OpenAI error.type == invalid_request_error / code ∈ invalid_request 系（既有语义）；
   b. codearts 华为码 error_code = InferHub.001001020*（图片参数错，translate_error 已归 400）。
2. 不短路（保持可切）：422、裸 400 无 error、error:{}、400 + AUTH/QUOTA/限流码、
   401/403/404/429/5xx、2xx、空体。
3. dispatch 端到端：首 provider 400+华为参数错 → 第二 provider 零调用、attempts 仅 1 条。

变异反证（QA 手工）：
- 去掉华为码识别 → V2/V7 红；
- 把 422 也短路 → V5 红；
- 把裸 400 短路 → V3 红。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import (  # noqa: E402
    failclass, loomy_client, prod_config, prod_dispatch, relay,
)

_TR = {"Content-Type": ["application/json"]}
_RAW = b'{"model":"kimi-k3","messages":[{"role":"user","content":"hi"}]}'


def _body(obj):
    return json.dumps(obj, ensure_ascii=False).encode()


# --- V1-V6：分类判据 ---
def test_v1_openai_invalid_request_type_shortcircuits():
    body = _body({"error": {"type": "invalid_request_error", "message": "bad param", "code": ""}})
    assert failclass.classify_failure(400, body) == failclass.BAD_REQUEST
    assert not failclass.retryable(failclass.classify_failure(400, body))


def test_v2_huawei_inferhub_param_code_shortcircuits():
    # codearts translate_error: InferHub.001001020* → (400, image_not_supported)
    body = _body({"error_code": "InferHub.001001020001", "error_msg": "image not supported"})
    cls = failclass.classify_failure(400, body)
    assert cls == failclass.BAD_REQUEST, cls
    assert not failclass.retryable(cls)


def test_v3_bare_400_stays_transient():
    assert failclass.classify_failure(400, b'not-json-body') == failclass.TRANSIENT
    assert failclass.retryable(failclass.classify_failure(400, b'not-json-body'))


def test_v8_nested_huawei_code_400_shortcircuits():
    # 现网 20:09 codearts 400 仍是 transient——顶层 error_code 形态未命中。
    # translate_error 同时兼容嵌套 error.code；判据必须同口径覆盖。
    body = _body({"error": {"code": "InferHub.001001020001", "message": "unsupported"}})
    cls = failclass.classify_failure(400, body)
    assert cls == failclass.BAD_REQUEST, cls
    assert not failclass.retryable(cls)


def test_v9_unknown_structured_code_400_shortcircuits():
    # 上游给了明确结构化错误码（非限流/鉴权等已知可切码）→ 明确拒绝，换家无用。
    body = _body({"error_code": "APIG.1234999", "error_msg": "invalid parameter"})
    cls = failclass.classify_failure(400, body)
    assert cls == failclass.BAD_REQUEST, cls
    assert not failclass.retryable(cls)


def test_v10_nested_message_only_400_shortcircuits():
    body = _body({"error": {"message": "model does not support this tool schema"}})
    cls = failclass.classify_failure(400, body)
    assert cls == failclass.BAD_REQUEST, cls


def test_v4_empty_error_object_stays_transient():
    body = _body({"error": {}})
    assert failclass.classify_failure(400, body) == failclass.TRANSIENT


def test_v5_422_semantics_unchanged_no_new_shortcircuit():
    # 本次只改 400 分支，不动 422 既有语义（含文本兜底归 BAD_REQUEST 的保真行为）。
    # 锁定「裸 422 / 422+结构化 error 仍可切」，防止有人顺手把 422 一并短路。
    assert failclass.classify_failure(422, b'not-json-body') == failclass.TRANSIENT
    body = _body({"error": {"message": "bad param data"}})
    assert failclass.classify_failure(422, body) == failclass.TRANSIENT
    assert failclass.retryable(failclass.classify_failure(422, b'not-json-body'))


def test_v6_400_with_auth_or_quota_code_stays_retryable():
    for code, expect in (("invalid_api_key", failclass.AUTH),
                         ("quota_exceeded", failclass.QUOTA),
                         ("rate_limit_exceeded", failclass.RATE_LIMIT)):
        body = _body({"error": {"code": code, "message": "x"}})
        cls = failclass.classify_failure(400, body)
        assert cls == expect, (code, cls)
        assert failclass.retryable(cls)


# --- V12-V13：2026-12-09 21:49 现网可靠性缺陷——双轨判据不一致 ---
# 现象：截图 21:49:17 codearts 400 被判 bad_request 短路，客户端直接收 400，五家不切。
# 取证：同一错误码在 HTTP 400 外壳 vs 2xx SSE 内嵌两条路径分类不同（TM.000010051
# 外壳=bad_request 短路 / SSE=model_unavailable 可切）——设计缺陷，必须同源。
def test_v12_known_huawei_codes_400_match_sse_map():
    """已知华为码在 400 外壳与 2xx SSE 帧上必须同分类（单一码表）。"""
    cases = {
        "TM.000010051": failclass.MODEL_UNAVAILABLE,  # 模型未启用/无权益 → 换家有意义
        # D′-1 2026-12-10：TM.00001041 实测是「并发会话数上限 3 个」（非 TPM 限流），
        # 独立分类 session_limit 以启用 180s 专用冷却；可切性不变（授权语义变更）。
        "TM.00001041": failclass.SESSION_LIMIT,        # 并发会话上限 → 可切
        "ModelArts.81114": failclass.QUOTA,            # TPM 限流 → 可切
        "APIG.0301": failclass.AUTH,                   # 签名错 → 可切（换账号）
        "APIG.0602": failclass.AUTH,                   # 凭据过期 → 可切
        "InferHub.4004.200": failclass.MODEL_UNAVAILABLE,
        "TM.00000001": failclass.BAD_REQUEST,          # WAF 拦截 → 明确拒绝，短路
        "InferHub.001001020001": failclass.BAD_REQUEST,  # 图片参数错 → 短路
    }
    for code, expect in cases.items():
        body = _body({"error_code": code, "error_msg": "upstream error"})
        cls = failclass.classify_failure(400, body)
        assert cls == expect, (code, cls, expect)


def test_v13_known_huawei_codes_retryability_consistent():
    """可切码不会被 400 外壳误短路（防 21:49 五家不切重演）。"""
    for code in ("TM.000010051", "TM.00001041", "ModelArts.81114", "APIG.0301", "APIG.0602"):
        body = _body({"error_code": code, "error_msg": "x"})
        assert failclass.retryable(failclass.classify_failure(400, body)) is True, code


# --- V7：dispatch 端到端短路（第二 provider 零调用） ---
def _cfg():
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test",
        "aliases": {"k": {"providers": ["trae", "relay"], "model": "real"}},
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
                      "relay": {"enabled": True, "state_file": ""}},
        "pool": {"selection_mode": "priority"},
    }).encode()
    return prod_config.load_prod_config(raw)


class _StubRelay:
    def pool_ref(self):
        return self

    def health(self):
        return (5, 10)


def test_v7_dispatch_shortcircuits_on_huawei_400():
    body = _body({"error_code": "InferHub.001001020001", "error_msg": "image not supported"})
    calls = {"trae": 0, "loomy": 0}

    class CountingTransport(relay.FakeTransport):
        def send(self, req):
            calls["trae"] += 1
            return super().send(req)

    class CountingLoomy(loomy_client.LoomyClient):
        def chat(self, *a, **kw):
            calls["loomy"] += 1
            return super().chat(*a, **kw)

    tr = CountingTransport([relay.Response(400, body, _TR)])
    lt = CountingLoomy(relay.FakeTransport([(200, _TR, b'{"choices":[]}')]))
    d = prod_dispatch.ProviderDispatcher(
        _cfg(), tr, _StubRelay(),
        loomy_client=lt,
        loomy_loader=lambda: {"cookie": "loomy_web_session=abc", "name": "local"})
    out = d.dispatch(_RAW, "application/json", "k", _cfg().aliases["k"])
    assert out.cls == failclass.BAD_REQUEST, out.cls
    assert calls["trae"] == 1
    assert calls["loomy"] == 0, calls  # 短路：第二家零调用
