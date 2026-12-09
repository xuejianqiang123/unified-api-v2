"""CodeArts P1 功能单测：body 规整/SSE/错误翻译/凭据/出站头（session_id 负向）/dispatch。"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from python_migration.unified_api import codearts_client as cc, relay

_FIXED = datetime(2026, 12, 3, 9, 30, 45, tzinfo=timezone.utc)
_CRED = {"access_key_id": "AK", "secret_access_key": "SK", "security_token": "STS",
         "expires_at": "2099-01-01T00:00:00Z"}


def test_body_eleven_fields_and_legacy_model_rewrite():
    up = json.loads(cc.build_upstream_body(
        {"messages": [{"role": "user", "content": "hi"}], "model": "gpt-4",
         "max_tokens": 999999, "reasoning_effort": "high", "stream": True,
         "tools": [{"type": "function"}], "tool_choice": "auto"}, model="my-alias"))
    assert up["model"] == "my-alias" and up["max_tokens"] == cc.MAX_TOKENS_CAP
    assert up["enable_thinking"] is True and up["stream_options"] == {"include_usage": True}
    assert up["tool_stream"] is False and "tools" in up and "tool_choice" in up
    assert set(up) <= {"messages", "model", "stream", "temperature", "max_tokens",
                       "enable_thinking", "tools", "tool_choice", "tool_stream",
                       "user_prompt", "stream_options"}  # 11 字段白名单


def test_body_default_and_thinking_override():
    up = json.loads(cc.build_upstream_body({"messages": [], "model": "m"}))
    assert up["max_tokens"] == cc.MAX_TOKENS_DEFAULT and up["enable_thinking"] is False
    up2 = json.loads(cc.build_upstream_body({"messages": [], "model": "m",
                                             "enable_thinking": True, "reasoning_effort": "none"}))
    assert up2["enable_thinking"] is True  # 显式优先


def test_unwrap_data_prefix_single_and_multi_frame():
    assert cc.unwrap_data_prefix(b'data:{"a":1}') == b'{"a":1}'
    assert cc.unwrap_data_prefix(b'data:{"a":1}\ndata:{"b":2}') == b'{"a":1}'


def test_rewrite_sse_line_only_first_model():
    line = b'data:{"model":"upstream-real","delta":{"content":"model":"keep"}}'
    out = cc.rewrite_sse_line(line, "my-alias")
    assert b'"model":"my-alias"' in out and out.count(b"my-alias") == 1
    assert b'"model":"keep"' in out
    assert cc.rewrite_sse_line(b'id:1', "m") == b'id:1'


def test_translate_error_exact_codes():
    assert cc.translate_error(400, b'{"error":{"code":"ModelArts.81114"}}')[:2] == (429, "upstream_tpm_limited")
    assert cc.translate_error(403, b'{"error_code":"TM.00000001"}')[:2] == (403, "upstream_waf_blocked")
    assert cc.translate_error(400, b'{"error_code":"TM.000000011"}')[1] == "upstream_error"  # 前缀不误判
    assert cc.translate_error(401, b'{}')[:2] == (502, "upstream_unauthorized")


def test_parse_credential_file_three_shapes():
    import pytest
    assert cc.parse_credential_file(json.dumps(_CRED).encode())["access_key_id"] == "AK"
    assert cc.parse_credential_file(json.dumps({"accounts": [_CRED]}).encode())["security_token"] == "STS"
    assert cc.parse_credential_file(json.dumps([{**_CRED, "expires_at": "2000-01-01T00:00:00Z"},
                                                 _CRED]).encode())["expires_at"] == "2099-01-01T00:00:00Z"
    with pytest.raises(ValueError):
        cc.parse_credential_file(b'{"accounts":[]}')


def test_client_chat_headers_have_sign_and_no_session_id():
    tr = relay.FakeTransport([relay.Response(200, b'{"ok":1}')])
    client = cc.CodeArtsClient(tr, now_fn=lambda: _FIXED)
    client.chat(_CRED, b'{"model":"m"}', "text/event-stream", model="m")
    req = tr.calls[0]
    hdrs = {k.lower(): v for k, v in req["headers"].items()}
    assert hdrs["user-agent"] == "codearts/1.0.0"
    assert hdrs["authorization"].startswith("SDK-HMAC-SHA256 Access=AK")
    assert hdrs["agent-type"] == "AgentCenter" and hdrs["x-security-token"] == "STS"
    assert "x-session-id" not in hdrs  # 负向：CodeArts 出站头族无 X-Session-Id
    assert req["url"].endswith(cc.CHAT_PATH)


def test_dispatch_codearts_unwired_without_client():
    assert cc.dispatch_codearts(None, _CRED, b"{}", "", "codearts", "a") is None
    assert cc.dispatch_codearts(object(), None, b"{}", "", "codearts", "a") is None


# --- 2026-12-09 401 真根因：content-type 出站须与签名 canonical 一致 ---
def test_sign_request_returns_content_type_for_transport():
    """sign_request 的返回头必须含 content-type=application/json（与 canonical 一致）。

    Go sign.go:89 把 content-type 放进返回 headers，doInternal 全量 Set 到请求；
    Python 旧实现只在内部 headers 字典算 canonical，未回传 → urllib 据 data=bytes
    自动补 form-urlencoded → 服务端验签不符 → APIG.0301 verify ak sk signature fail。
    """
    body = b'{"model":"m","messages":[]}'
    out = cc.sign_request("AK", "SK", "ST", "POST",
                          "https://snap-access.cn-north-4.myhuaweicloud.com/api/v2/chat/completions",
                          body, {"agent-type": cc.AGENT_TYPE}, now_fn=lambda: _FIXED)
    assert out.get("content-type") == "application/json"


def test_client_chat_outbound_content_type_matches_signature():
    """client.chat 出站头必须有 application/json，否则 urllib 补 form-urlencoded 致验签失败。"""
    tr = relay.FakeTransport([relay.Response(200, b'{"ok":1}')])
    client = cc.CodeArtsClient(tr, now_fn=lambda: _FIXED)
    client.chat(_CRED, b'{"model":"m"}', "text/event-stream", model="m")
    hdrs = {k.lower(): v for k, v in tr.calls[0]["headers"].items()}
    assert hdrs.get("content-type") == "application/json"
    # SignedHeaders 声明了 content-type，出站就必须真的带上它
    assert "content-type" in hdrs["authorization"].split("SignedHeaders=")[1].split(",")[0]
