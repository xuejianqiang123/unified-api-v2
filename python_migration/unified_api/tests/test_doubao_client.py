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


def test_pump_chunk_delta_and_chunk_both_kept_in_order():
    """2026-12-11 新端点：delta 裸片与 block 分片都收，按到达顺序拼接（用户授权语义变更）。"""
    raw = (b'event: CHUNK_DELTA\ndata: {"text":"DELTA"}\n\n'
           b'event: STREAM_CHUNK\ndata: {"patch_op":[{"patch_value":{"content_block":'
           b'[{"block_type":10000,"content":{"text_block":{"text":"CHUNK"}}}]}}]}\n\n')
    events, _ = dc.pump_events(raw)
    content = "".join(t for k, t in events if k == "content")
    assert content == "DELTACHUNK", f"两类正文片应按到达顺序全收: {content!r}"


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


# ---- 2026-12-11 新端点正文聚合判据（按到达顺序全收、不去重）----
def _chunk_frame(block_id: str, text: str, *, summary: bool = False) -> bytes:
    tb = {"summary": text} if summary else {"text": text}
    obj = {"patch_op": [{"patch_value": {"content_block": [
        {"block_type": 10000, "block_id": block_id, "content": {"text_block": tb}}]}}]}
    return ('event: STREAM_CHUNK\ndata: ' + json.dumps(obj, ensure_ascii=False) + '\n\n').encode()


def _delta_frame(text: str) -> bytes:
    return ('event: CHUNK_DELTA\ndata: ' + json.dumps({"text": text}, ensure_ascii=False) + '\n\n').encode()


def test_new_endpoint_interleaved_fragments_in_order():
    """delta 裸片与 block 分片交错到达 → 按到达顺序拼接，不重排不去重。"""
    raw = (_chunk_frame("b1", "开头") + _delta_frame("中间裸片") +
           _chunk_frame("b2", "结尾") +
           b'event: SSE_REPLY_END\ndata: {"end_type":1}\n\n')
    events, _ = dc.pump_events(raw)
    content = "".join(t for k, t in events if k == "content")
    assert content == "开头中间裸片结尾", f"交错分片应按到达顺序拼: {content!r}"


def test_new_endpoint_summary_and_empty_skipped():
    """10000 text_block 的 {summary} 与 {} 是非正文，不进 content。"""
    raw = (_chunk_frame("b1", "正在思考", summary=True)
           + _chunk_frame("b2", "") + _chunk_frame("b3", "真正文"))
    events, _ = dc.pump_events(raw)
    content = "".join(t for k, t in events if k == "content")
    assert content == "真正文", f"summary/空帧应跳过: {content!r}"


def test_new_endpoint_reasoning_and_content_separated():
    """10040 thinking→reasoning，不混进 content；10000→content。"""
    think = ('event: STREAM_CHUNK\ndata: ' + json.dumps({"patch_op": [
        {"patch_value": {"content_block": [{"block_type": 10040,
         "content": {"thinking_block": {"streaming_title": "思考中"}}}]}}]},
        ensure_ascii=False) + '\n\n').encode()
    raw = think + _chunk_frame("b1", "正文")
    events, _ = dc.pump_events(raw)
    assert "".join(t for k, t in events if k == "reasoning") == "思考中"
    assert "".join(t for k, t in events if k == "content") == "正文"


def test_new_endpoint_no_dedup_duplicate_fragments_kept():
    """社区同款：不做文本去重，同内容分片到达两次就拼两次（保顺序不保去重）。"""
    raw = _chunk_frame("b1", "重复") + _chunk_frame("b1", "重复")
    events, _ = dc.pump_events(raw)
    content = "".join(t for k, t in events if k == "content")
    assert content == "重复重复", f"不去重语义: {content!r}"


# ---- 2026-12-11 markdown 标题丢失根治：data payload 内 \n 不得还原 ----
def test_decode_keeps_json_payload_newlines():
    """sidecar envelope 的 data: JSON 内字面 \\n（markdown 换行）必须保留，
    否则 json.loads 报 Unterminated string，整帧（含标题）被丢弃。"""
    frame = (b'id: 11\\nevent: STREAM_CHUNK\\ndata: {"text":"# \\u6807\\u9898\\n\\n**1**"}')
    raw = b'data: ' + frame + b'\\n\\n\n' + b'data: [DONE]\n\n'
    out = dc.decode_sidecar_stream(raw)
    # 还原后应为标准 SSE 帧，且 data payload 内 \n 仍是字面
    assert b'event: STREAM_CHUNK' in out
    data_line = [ln for ln in out.split(b'\n') if ln.startswith(b'data:')][0]
    obj = json.loads(data_line[5:].strip())
    assert obj['text'] == '# 标题\n\n**1**', f"markdown 换行应保留: {obj['text']!r}"


def test_pump_keeps_markdown_title_from_frame():
    """带 markdown 换行的标题帧应被 pump 收进正文，不因解析失败丢失。"""
    frame = (b'id: 11\\nevent: STREAM_CHUNK\\ndata: {"patch_op":[{"patch_value":'
             b'{"content_block":[{"block_type":10000,"content":{"text_block":'
             b'{"text":"# \\u6807\\u9898\\n\\n\\u6b63\\u6587"}}}]}}]}')
    raw = b'data: ' + frame + b'\\n\\n\n' + b'data: [DONE]\n\n'
    plain = dc.decode_sidecar_stream(raw)
    evs, _ = dc.pump_events(plain)
    content = "".join(t for k, t in evs if k == "content")
    assert content == '# 标题\n\n正文', f"markdown 标题应保留: {content!r}"
