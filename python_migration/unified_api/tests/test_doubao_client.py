"""豆包出站 client 单测：纯函数转换 + dispatch 分支（不联网、不碰签到写、不重导 Cookie）。"""
from __future__ import annotations

import json

from python_migration.unified_api import doubao_client as dc
from python_migration.unified_api import failclass, relay


def _body(msgs, stream=True):
    return json.dumps({"model": "deepseek-v4-flash", "messages": msgs,
                       "stream": stream}, ensure_ascii=False).encode()


def test_last_user_text_string_and_array():
    b = _body([{"role": "system", "content": "sys"},
               {"role": "user", "content": "最后问题"},
               {"role": "assistant", "content": "回答"},
               {"role": "user", "content": [{"type": "text", "text": "数组问题"}]}])
    assert dc.last_user_text(b) == "数组问题"


def test_last_user_text_invalid_body():
    assert dc.last_user_text(b"not json") == ""
    assert dc.last_user_text(b'{"messages":"x"}') == ""


def test_decode_envelope_unescapes_frames_and_stops_at_done():
    raw = (b'data: event: CHUNK_DELTA\\ndata: {"text":"hi"}\\n\\n\n'
           b'data: event: SSE_REPLY_END\\ndata: {"end_type":1}\\n\\n\n'
           b'data: [DONE]\n\n'
           b'data: event: CHUNK_DELTA\\ndata: {"text":"AFTER"}\\n\\n')
    out = dc.decode_sidecar_stream(raw)
    assert b'event: CHUNK_DELTA\ndata: {"text":"hi"}\n\n' in out
    assert b"AFTER" not in out  # [DONE] 之后丢弃


def test_pump_chunk_delta_priority_over_stream_chunk():
    raw = (b'event: CHUNK_DELTA\ndata: {"text":"DELTA"}\n\n'
           b'event: STREAM_CHUNK\ndata: {"patch_op":[{"patch_value":{"content_block":'
           b'[{"block_type":10000,"content":{"text_block":{"text":"CHUNK"}}}]}}]}\n\n')
    events, _ = dc.pump_events(raw)
    assert ("content", "DELTA") in events
    assert all(t != "CHUNK" for _, t in events)  # delta 优先，chunk 被吞


def test_pump_stream_chunk_text_and_reasoning():
    raw = (b'event: STREAM_CHUNK\ndata: {"patch_op":[{"patch_value":{"content_block":['
           b'{"block_type":10000,"content":{"text_block":{"text":"\\u6b63\\u6587"}}},'
           b'{"block_type":10040,"content":{"thinking_block":{"streaming_title":"\\u601d\\u8003\\u4e2d"}}}'
           b']}}]}\n\n')
    events, _ = dc.pump_events(raw)
    assert ("content", "正文") in events
    assert ("reasoning", "思考中") in events


def test_pump_ack_conversation_and_brief_fallback():
    raw = (b'event: SSE_ACK\ndata: {"ack_client_meta":{"conversation_id":"conv-1"}}\n\n'
           b'event: SSE_REPLY_END\ndata: {"end_type":1,"msg_finish_attr":{"brief":"\\u515c\\u5e95\\u7b54\\u6848"}}\n\n')
    events, conv = dc.pump_events(raw)
    assert conv == "conv-1"
    assert ("content", "兜底答案") in events


def test_pump_brief_not_duplicated_when_text_exists():
    raw = (b'event: CHUNK_DELTA\ndata: {"text":"\\u5df2\\u6709\\u6b63\\u6587"}\n\n'
           b'event: SSE_REPLY_END\ndata: {"end_type":1,"msg_finish_attr":{"brief":"\\u5df2\\u6709\\u6b63\\u6587"}}\n\n')
    events, _ = dc.pump_events(raw)
    assert [t for k, t in events if k == "content"] == ["已有正文"]


def test_render_sse_frames_and_done():
    out = dc.render_sse([("content", "a"), ("reasoning", "r")], "m", "key")
    chunks = [c for c in out.split(b"\n\n") if c]
    assert chunks[-1] == b"data: [DONE]"
    assert b'"content": "a"' in out
    assert b'"reasoning_content": "r"' in out
    assert b'"finish_reason": "stop"' in out


def test_render_completion_fields():
    out = dc.render_completion([("content", "答案")], "alias", "key")
    obj = json.loads(out)
    assert obj["object"] == "chat.completion"
    assert obj["model"] == "alias"
    assert obj["choices"][0]["message"]["content"] == "答案"
    assert obj["choices"][0]["finish_reason"] == "stop"


def test_conversation_store_roundtrip_and_ttl(tmp_path):
    store = dc.ConversationStore(tmp_path / "conv.json")
    assert store.get("k") == ""
    store.set("k", "cid-1")
    assert store.get("k") == "cid-1"
    expired = dc.ConversationStore(tmp_path / "conv.json", ttl_seconds=1)
    expired.set("k", "cid-2")
    # TTL=1：写入瞬间不会过期，断言能读回
    assert expired.get("k") == "cid-2"


def test_dispatch_doubao_no_client_or_no_cookie_returns_none():
    body = _body([{"role": "user", "content": "hi"}])
    assert dc.dispatch_doubao(None, {"cookie": "x"}, body, "", "doubao", "a") is None
    assert dc.dispatch_doubao(object(), {"name": "n"}, body, "", "doubao", "a") is None


def test_dispatch_doubao_full_flow_stream(tmp_path):
    class FakeTransport:
        def __init__(self):
            self.sent = []

        def send(self, req):
            self.sent.append(req)
            raw = (b'data: event: SSE_ACK\\ndata: {"ack_client_meta":{"conversation_id":"c9"}}\\n\\n\n'
                   b'data: event: CHUNK_DELTA\\ndata: {"text":"\\u4f60\\u597d"}\\n\\n\n'
                   b'data: [DONE]\n\n')
            return relay.Response(200, raw, {"Content-Type": ["text/event-stream"]})

    tr = FakeTransport()
    client = dc.DoubaoClient(tr, config={"model_aliases": {"deepseek-v4-flash": "person-x"},
                                         "work_mode": {"reasoning_effort": "4", "bot_id": "b1",
                                                       "enabled": True}})
    store = dc.ConversationStore(tmp_path / "conv.json")
    body = _body([{"role": "user", "content": "hi"}])
    out = dc.dispatch_doubao(client, {"name": "acc", "cookie": "sessionid=x; msToken=y"},
                             body, "text/event-stream", "doubao", "alias",
                             conv_key="s:panel-test", store=store, model="deepseek-v4-flash")
    assert out.status == 200 and out.ok
    assert b'"content": "\xe4\xbd\xa0\xe5\xa5\xbd"' in out.body  # 你好
    assert b"data: [DONE]" in out.body
    assert store.get("s:panel-test") == "c9"
    sent = json.loads(tr.sent[0].body)
    assert sent["model_item_key"] == "person-x"
    assert sent["reasoning_effort"] == "4" and sent["bot_id"] == "b1"
    assert "msToken=y" in sent["cookie"]


def test_dispatch_doubao_upstream_error_502():
    class Bad:
        def chat(self, *a, **k):
            from python_migration.unified_api.relay import Response
            return Response(500, b'{"error":"boom"}', {})

    body = _body([{"role": "user", "content": "hi"}])
    out = dc.dispatch_doubao(Bad(), {"name": "n", "cookie": "x"}, body, "", "doubao", "a")
    assert out.status == 500
    assert out.cls == failclass.classify_failure(500, b"")


def test_dispatch_doubao_empty_sse_is_empty_class():
    class Empty:
        def chat(self, *a, **k):
            return relay.Response(200, b"data: [DONE]\n\n", {})

    body = _body([{"role": "user", "content": "hi"}])
    out = dc.dispatch_doubao(Empty(), {"name": "n", "cookie": "x"}, body, "", "doubao", "a")
    assert out.cls == failclass.EMPTY
