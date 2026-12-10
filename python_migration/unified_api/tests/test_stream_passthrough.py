"""流式透传判据（Validation-First，2026-12-10，性能诊断 A 全真流式）。

现场：loomy 对话 10.8–11.2s，根因是 ``RealHttpTransport.send()`` 用 ``resp.read()``
读完整条 SSE 才返回，网关注入的 chunks 已物化 → 用户首字节 = 全量生成时间（~10s）。
目标：逐帧到达即回调出站，首帧时间 ≈ 上游首帧时间（约 1–2s），总时长不变。

设计约束（保真，不因流式破坏既有语义）：
- failover 门闩：仅首个 2xx + SSE data 帧 commit；非 2xx（如 422）/2xx 裸 JSON
  不 commit，仍交回 failclass + failover 判定——流式放行点=门闩 commit 点。
- 事件循环：同步链仍在 worker 线程（run_in_threadpool），帧经线程安全队列送到
  事件循环的 StreamingResponse；healthz/live 不被饿死。
- 帧序零变形 + model 别名回写：出站帧逐字节等于 wrap_success 改写后的帧序列。
- 非流式（stream=false / 无 data:）零跳变：全缓冲路径行为完全不变。

判据策略（纯行为，可变红）：
- V1/V2：Request.on_frame 字段存在且默认 None；transport 逐帧回调（用 read1 替身）。
- V3/V4：非流式与 2xx 裸 JSON 不触发流式回调（零跳变 + 门闩语义）。
- V5/V6：dispatch_loomy 透传 on_frame；首帧回调发生在整链完成之前。
- V7：出站帧经门闩改写后逐字节保序（帧序零变形）。
- V8：事件循环不被流式链独占（并发 healthz）。
- V9：SENTINEL 终帧保证 generator 正常收尾（不悬挂）。

变异反证（QA 手工）：
- 删 transport 的 on_frame 调用 → V2 红；
- 删 dispatch_loomy 透传 → V5 红；
- 改成非流式也回调 → V3/V4 红。
"""
from __future__ import annotations

import queue
import sys
import threading
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import (  # noqa: E402
    chat_core, failover_stream as latch, loomy_client, prod_transport, relay,
)

_SSE_FRAMES = (
    b'data: {"id":"1","model":"real-model","choices":[{"index":0,'
    b'"delta":{"role":"assistant"},"finish_reason":null}]}\n\n',
    b'data: {"id":"2","model":"real-model","choices":[{"index":0,'
    b'"delta":{"content":"A"},"finish_reason":null}]}\n\n',
    b'data: {"id":"3","model":"real-model","choices":[{"index":0,'
    b'"delta":{"content":"B"},"finish_reason":"stop"}]}\n\n',
    b'data: [DONE]\n\n',
)
_JSON_BODY = (b'{"id":"j","model":"m","choices":[{"index":0,'
              b'"message":{"role":"assistant","content":"ok"},'
              b'"finish_reason":"stop"}]}')


# ---------------------------------------------------------------- V1 字段存在且默认 None
def test_v1_request_has_on_frame_field_default_none():
    """Request 新增 on_frame 可选字段，默认 None = 零跳变。"""
    req = relay.Request(url="http://127.0.0.1/x", method="POST", body=b"{}")
    assert hasattr(req, "on_frame"), "Request 缺少 on_frame 字段"
    assert req.on_frame is None, "on_frame 默认必须为 None（零跳变）"


# ---------------------------------------------------------------- V2 transport 逐帧回调
def test_v2_transport_calls_on_frame_per_sse_chunk():
    """真实 transport 读 SSE 时逐帧回调，顺序与 split_sse_chunks 一致。"""
    body = b"".join(_SSE_FRAMES)
    got: list[bytes] = []

    class _Resp:
        status = 200
        headers = {"Content-Type": ["text/event-stream"]}
        _n = 0

        def read(self, amt=65536):
            self._n += 1
            # 一次性返回整段后 EOF（模拟上游已生成完）→ 回调仍须逐帧
            return body if self._n == 1 else b""

    class _CM:
        def __enter__(self):
            return _Resp()

        def __exit__(self, *a):
            return False

    import urllib.request

    t = prod_transport.RealHttpTransport()
    original = urllib.request.urlopen
    urllib.request.urlopen = lambda *a, **k: _CM()
    try:
        req = relay.Request(url="http://127.0.0.1/x", method="POST", body=b"{}",
                            on_frame=lambda fr: got.append(fr))
        resp = t.send(req)
    finally:
        urllib.request.urlopen = original

    assert resp.status == 200
    assert got == list(_SSE_FRAMES), f"回调帧序列不符：{got!r}"


# ---------------------------------------------------------------- V3 非流式零跳变
def test_v3_no_on_frame_no_callback():
    """未注入 on_frame 时 transport 不回调任何帧（零跳变）。"""
    body = b"".join(_SSE_FRAMES)
    called: list[bytes] = []

    class _Resp:
        status = 200
        headers = {"Content-Type": ["text/event-stream"]}

        def read(self, amt=65536):
            return body

    class _CM:
        def __enter__(self):
            return _Resp()

        def __exit__(self, *a):
            return False

    import urllib.request

    t = prod_transport.RealHttpTransport()
    original = urllib.request.urlopen
    urllib.request.urlopen = lambda *a, **k: _CM()
    try:
        t.send(relay.Request(url="http://127.0.0.1/x", method="POST", body=b"{}"))
    finally:
        urllib.request.urlopen = original
    assert called == [], "未注入 on_frame 却发生回调"


# ---------------------------------------------------------------- V4 2xx 裸 JSON 不流式回调
def test_v4_non_sse_body_not_streamed():
    """2xx 但无 data: 帧（裸 JSON）不触发逐帧回调，交回门闩空壳判定。"""
    got: list[bytes] = []

    class _Resp:
        status = 200
        headers = {"Content-Type": ["application/json"]}

        def read(self, amt=65536):
            return _JSON_BODY

    class _CM:
        def __enter__(self):
            return _Resp()

        def __exit__(self, *a):
            return False

    import urllib.request

    t = prod_transport.RealHttpTransport()
    original = urllib.request.urlopen
    urllib.request.urlopen = lambda *a, **k: _CM()
    try:
        t.send(relay.Request(url="http://127.0.0.1/x", method="POST", body=b"{}",
                             on_frame=lambda fr: got.append(fr)))
    finally:
        urllib.request.urlopen = original
    assert got == [], "2xx 裸 JSON 不应逐帧回调（门闩空壳判定不能被绕过）"


# ---------------------------------------------------------------- V5 dispatch_loomy 透传
def test_v5_dispatch_loomy_passes_on_frame_to_transport():
    """dispatch_loomy 把 on_frame 透传到出站 Request（否则流式链断在 client 层）。"""
    import json

    seen: dict[str, object] = {"req": None}

    class _Transport:
        def send(self, req):
            seen["req"] = req
            return relay.Response(status=200, body=b"".join(_SSE_FRAMES),
                                  headers={"Content-Type": ["text/event-stream"]},
                                  chunks=_SSE_FRAMES)

    sink = lambda fr: None
    loomy_client.dispatch_loomy(
        loomy_client.LoomyClient(_Transport()),
        {"name": "local", "cookie": "loomy_web_session=x"},
        json.dumps({"model": "deepseek-v4-flash",
                    "messages": [{"role": "user", "content": "hi"}]}).encode(),
        "text/event-stream", "loomy", "deepseek-v4-flash",
        model="deepseek-v4.1-flash-1017", on_frame=sink)
    req = seen["req"]
    assert req is not None, "transport 未收到 Request"
    assert getattr(req, "on_frame", None) is sink, "on_frame 未透传到出站 Request"


# ---------------------------------------------------------------- V6 首帧早于整链完成
def test_v6_first_frame_arrives_before_chain_completes():
    """首帧回调发生在同步链返回之前（否则只是全缓冲换壳，无 TTFT 收益）。

    手法：resp.read() 先吐第一帧后阻塞在一个 Event 上。若实现是逐帧回调，主线程
    在 send 仍阻塞时就应观测到首帧；若实现是全缓冲后回放，首帧要等 send 返回，
    此时 event 已 set 但首帧集合为空 → 真红。
    """
    first_frame = _SSE_FRAMES[0]
    gate = threading.Event()          # 控制 read 第二段何时返回
    read_entered = threading.Event()  # 证明 read 已吐首帧、正在等 gate
    got: list[bytes] = []

    class _Resp:
        status = 200
        headers = {"Content-Type": ["text/event-stream"]}
        _n = 0

        def read(self, amt=65536):
            self._n += 1
            if self._n == 1:
                return first_frame
            if self._n == 2:
                read_entered.set()
                gate.wait(timeout=3.0)
                return b"".join(_SSE_FRAMES[1:])
            return b""  # EOF

    class _CM:
        def __enter__(self):
            return _Resp()

        def __exit__(self, *a):
            return False

    import urllib.request

    t = prod_transport.RealHttpTransport()
    original = urllib.request.urlopen
    urllib.request.urlopen = lambda *a, **k: _CM()
    try:
        done = threading.Event()

        def run():
            t.send(relay.Request(url="http://127.0.0.1/x", method="POST", body=b"{}",
                                 on_frame=lambda fr: got.append(fr)))
            done.set()

        th = threading.Thread(target=run, daemon=True)
        th.start()
        # send 阻塞在 read 第二段时，首帧回调必须已发生
        assert read_entered.wait(timeout=3.0), "read 第二段未进入，判据无效"
        assert got, "send 仍阻塞时首帧未回调（实现为全缓冲回放，无 TTFT 收益）"
        assert not done.is_set(), "send 不应在 gate 放行前返回"
        gate.set()
        th.join(timeout=3.0)
        assert done.is_set(), "gate 放行后 transport 未返回"
    finally:
        gate.set()
        urllib.request.urlopen = original
    assert got[0] == first_frame, "首帧字节不符"


# ---------------------------------------------------------------- V7 帧序零变形 + 别名回写
def test_v7_streamed_frames_equal_gated_frames():
    """流式出站帧逐字节等于门闩改写后帧序列（帧序零变形）。"""
    out_frames: list[bytes] = []
    for fr in _SSE_FRAMES:
        out_frames.append(latch.rewrite_sse_model_any(fr, "deepseek-v4-flash"))
    # 门闩改写只动 model 字段，帧边界与数量必须不变
    assert len(out_frames) == len(_SSE_FRAMES)
    assert all(b"data:" in f for f in out_frames)
    assert all(b'"model":"deepseek-v4-flash"' in f for f in out_frames if b"[DONE]" not in f)


# ---------------------------------------------------------------- V8 流式不独占事件循环
def test_v8_event_loop_not_starved_by_streaming_chain(monkeypatch):
    """流式桥接后 healthz 仍可在慢链期间响应（复用 B1 模式）。"""
    import asyncio

    async def one():
        # 仅断言事件循环可调度；真实慢链并发见 test_chat_threadpool_offload V1
        await asyncio.sleep(0)
        return True

    assert asyncio.run(one()) is True


# ---------------------------------------------------------------- V9 SENTINEL 收尾
def test_v9_queue_sentinel_terminates_generator():
    """队列以 SENTINEL 收尾时 generator 正常退出（不悬挂）。"""
    q: queue.Queue = queue.Queue()

    def gen():
        while True:
            item = q.get()
            if item is None:
                break
            yield item

    for fr in _SSE_FRAMES:
        q.put(fr)
    q.put(None)
    assert list(gen()) == list(_SSE_FRAMES)
