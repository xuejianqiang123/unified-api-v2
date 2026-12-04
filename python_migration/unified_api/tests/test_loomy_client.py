"""Loomy provider client 单测（纯 Python；请求体折 content、SSE 会话 id、透传、无账号未接线）。"""
from __future__ import annotations

import json
from pathlib import Path

from python_migration.unified_api import loomy_client as lc, relay, session_ids


def test_build_body_folds_messages_and_instruction():
    raw = json.dumps({"model": "m", "messages": [
        {"role": "system", "content": "你是X"},
        {"role": "user", "content": "你好"}]}).encode()
    out = json.loads(lc.build_loomy_body(raw, ""))
    assert out["model"] == "m" and out["messageId"]
    assert "你是X" in out["content"] and "你好" in out["content"]
    assert isinstance(out["content"], str)  # 不是 role 数组
    assert "不要调用你自己的工具" in out["content"]  # 指令头保真


def test_build_body_with_conversation_uses_reminder():
    raw = json.dumps({"model": "m", "messages": [{"role": "user", "content": "续问"}]}).encode()
    out = json.loads(lc.build_loomy_body(raw, "conv-123"))
    assert out["conversationId"] == "conv-123"
    assert "继续按我的要求回答" in out["content"]  # 续轮提醒头
    assert "你是助手。请严格" not in out["content"]  # 不重复首轮指令


def test_build_body_array_content():
    raw = json.dumps({"model": "m", "messages": [{"role": "user", "content": [
        {"type": "text", "text": "看"}, {"type": "image_url", "image_url": {"url": "x"}}]}]}).encode()
    out = json.loads(lc.build_loomy_body(raw, ""))
    assert "看" in out["content"]


def test_build_body_invalid():
    assert lc.build_loomy_body(b"not json") is None
    assert lc.build_loomy_body(b"{}") is None


def test_conversation_store_roundtrip_and_ttl(tmp_path: Path):
    p = tmp_path / "loomy" / "conversations.json"
    st = lc.ConversationStore(p, ttl_seconds=100)
    assert st.get("s", "m", "acc") == ""
    st.set("s", "m", "acc", "conv-1")
    assert st.get("s", "m", "acc") == "conv-1"
    assert st.get("s", "m", "other") == ""  # 分键
    st2 = lc.ConversationStore(p, ttl_seconds=-1)  # 不过期
    st2.set("s", "m", "acc", "conv-2")
    assert st2.get("s", "m", "acc") == "conv-2"


def test_dispatch_transparent_sse_and_conv_saved(tmp_path: Path):
    sse = (b'data: {"choices":[{"delta":{"role":"assistant"},"finish_reason":null}],'
           b'"loomy":{"conversation_id":"conv-new"}}\n\n'
           b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
           b'data: [DONE]\n\n')
    tr = relay.FakeTransport([relay.Response(200, sse, headers={"Content-Type": ["text/event-stream"]})])
    client = lc.LoomyClient(tr)
    st = lc.ConversationStore(tmp_path / "conv.json")
    acc = {"name": "local", "cookie": "loomy_web_session=abc"}
    body = json.dumps({"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode()
    out = lc.dispatch_loomy(client, acc, body, "", "loomy", "a", store=st)
    assert out is not None and out.status == 200 and out.body == sse  # SSE 原样透传
    sess = session_ids.loomy_session_key(body, "")
    assert st.get(sess, "m", "local") == "conv-new"  # 会话 id 落盘（键=派生会话键）
    # 出站头族：Cookie 在、无 X-Session-Id（G19 红线）
    headers = tr.calls[0]["headers"]
    assert headers["Cookie"] == "loomy_web_session=abc"
    assert "x-session-id" not in json.dumps(headers).lower()


def test_dispatch_no_account_is_unwired():
    tr = relay.FakeTransport([])
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "hi"}]}).encode()
    assert lc.dispatch_loomy(lc.LoomyClient(tr), None, body, "", "loomy", "a") is None
    assert lc.dispatch_loomy(lc.LoomyClient(tr), {"name": "x", "cookie": ""}, body, "", "loomy", "a") is None
    assert not tr.calls  # 无账号绝不发请求（不造空 Cookie）


def test_dispatch_upstream_error_is_502():
    tr = relay.FakeTransport([relay.Response(403, b'{"error":"forbidden"}')])
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "hi"}]}).encode()
    out = lc.dispatch_loomy(lc.LoomyClient(tr), {"name": "local", "cookie": "loomy_web_session=x"},
                            body, "", "loomy", "a")
    assert out is not None and out.status == 403
