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


# ---- 2026-12-11 422 根治：单条 content 按 UTF-8 字节裁剪（实测上游 32KB 硬限）----
def test_fit_trims_by_bytes_not_chars():
    """中文 3 字节/字符：字符预算会放进 30720 字符=92160 字节 → 422。"""
    text = "长" * 40000
    out = lc._fit(text, lc._MAX_CONTENT_BYTES)
    assert len(out.encode("utf-8")) <= lc._MAX_CONTENT_BYTES
    assert out.endswith(lc._TRUNC_MARK)
    assert 9000 < len(out) < 11000, "应裁到约 10K 中文字符（30KB 字节），非 30K 字符"


def test_fit_never_splits_multibyte():
    for ch in ("长", "🙂", "é", "汉"):
        out = lc._fit(ch * 1000, 100)
        raw = out.encode("utf-8")
        assert len(raw) <= 100 + len(lc._TRUNC_MARK.encode("utf-8"))
        raw.decode("utf-8")  # 不抛 = 未切断多字节
        assert out.endswith(lc._TRUNC_MARK)


def test_build_body_large_utf8_stays_under_limit():
    """回归判据：用旧字符口径会超限的真实向量（大中文输入）。"""
    big = "长文本" * 20000
    raw = json.dumps({"model": "m", "messages": [{"role": "user", "content": big}]}).encode()
    out = json.loads(lc.build_loomy_body(raw, ""))
    size = len(out["content"].encode("utf-8"))
    assert size <= lc._MAX_CONTENT_BYTES, f"content {size}B 超预算，必触发上游 422"
    assert out["content"].endswith(lc._TRUNC_MARK)


def test_build_body_system_plus_user_under_limit():
    big_sys = "系统设定" * 20000
    big_user = "用户消息" * 20000
    raw = json.dumps({"model": "m", "messages": [
        {"role": "system", "content": big_sys},
        {"role": "user", "content": big_user}]}).encode()
    out = json.loads(lc.build_loomy_body(raw, ""))
    size = len(out["content"].encode("utf-8"))
    assert size <= lc._MAX_CONTENT_BYTES, f"system+user 拼接 {size}B 超预算"


# ---- 2026-12-11 追踪头：上游缺头会挂起到首帧超时（社区 §2 + 本机 A/B 实测）----
def test_dispatch_sends_tracing_headers(tmp_path: Path):
    """traceparent/chatid/msgid/loomy-version/invokeorigin 必带，形态照社区实测。"""
    import re
    sse = b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
    tr = relay.FakeTransport([relay.Response(200, sse, headers={"Content-Type": ["text/event-stream"]})])
    client = lc.LoomyClient(tr)
    acc = {"name": "local", "cookie": "loomy_web_session=abc"}
    body = json.dumps({"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode()
    out = lc.dispatch_loomy(client, acc, body, "", "loomy", "a")
    assert out is not None and out.ok
    h = tr.calls[0]["headers"]
    assert re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-01", h["traceparent"]), h["traceparent"]
    assert re.fullmatch(r"chat-[0-9a-f-]{36}", h["chatid"]), h["chatid"]
    assert re.fullmatch(r"msg-[0-9a-f-]{36}", h["msgid"]), h["msgid"]
    assert h["loomy-version"] == "0.9.36"
    assert h["invokeorigin"] == "user"
    assert "x-session-id" not in json.dumps(h).lower()  # G19 红线不破
