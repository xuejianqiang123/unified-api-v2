"""RealHttpTransport 预算执行路径测试（契约 §1.7 超时行）：真实 socket 边界。

机械纪律锚点：
- 连接 ≤ connect；首帧（含响应头）≤ first_frame；帧间 idle ≤ idle；总 ≤ total；
- 流式中途超时 = 关闭连接、**已读帧保留**；非流式超时/首帧前超时 = 归一
  502 upstream_unreachable（截断 JSON 绝不回放）；
- 不传 budget 仍走原 urllib 路径（既有行为零改动）。
"""
from __future__ import annotations

import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from python_migration.unified_api import relay
from python_migration.unified_api.prod_transport import RealHttpTransport

SSE_FRAME = b'data: {"choices":[{"delta":{"content":"A"}}]}\n\n'


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):  # 静默测试服务日志
        pass

    def do_GET(self):  # noqa: N802
        if self.path == "/json":
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/slow-head":
            time.sleep(0.6)  # 首帧预算（0.2s）内连响应头都不给
            self.send_response(200)
            self.end_headers()
        elif self.path == "/stall":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(SSE_FRAME)
            self.wfile.flush()
            time.sleep(1.0)  # 帧间 idle 预算（0.2s）后才给第二帧
            self.wfile.write(SSE_FRAME)
        elif self.path == "/long-stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for _ in range(20):  # 每 0.1s 一帧，超出总预算 0.5s
                self.wfile.write(SSE_FRAME)
                self.wfile.flush()
                time.sleep(0.1)
        elif self.path == "/slow-body":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            time.sleep(0.8)  # 非流式总预算（0.5s）内不给 body
            self.wfile.write(b'{"partial":true}')
        elif self.path == "/rst":
            # 发一帧内容并确保客户端读走后 RST：连接断中断，已读帧应保留
            # （中断不分种类，契约 :543 补钉 / H8-4 组合③同源）。
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(SSE_FRAME)
            self.wfile.flush()
            time.sleep(0.2)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                       struct.pack("ii", 1, 0))
            self.connection.close()
        elif self.path == "/rst-now":
            # 一字节不发直接 RST：首帧前断连，归一 502（不许保成 200 空壳）。
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                       struct.pack("ii", 1, 0))
            self.connection.close()

    def do_POST(self):  # noqa: N802
        self.do_GET()


@pytest.fixture()
def base_url():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _req(base_url, path, budget, body=b"", method="GET"):
    return relay.Request(url=base_url + path, method=method, body=body,
                         headers={"Content-Type": "application/json"}, budget=budget)


def test_happy_json_within_budget(base_url):
    t = RealHttpTransport()
    r = t.send(_req(base_url, "/json", relay.TimeoutBudget(connect=2, total=5)))
    assert r.status == 200 and r.body == b'{"ok":true}'


def test_no_budget_keeps_urllib_path(base_url):
    t = RealHttpTransport()
    r = t.send(relay.Request(url=base_url + "/json", method="GET"))
    assert r.status == 200 and r.body == b'{"ok":true}'


def test_connect_refused_unreachable():
    t = RealHttpTransport()
    # 端口 1 无服务：连接失败归一 502 upstream_unreachable。
    r = t.send(relay.Request(url="http://127.0.0.1:1/x", method="GET",
                             budget=relay.TimeoutBudget(connect=0.5, total=1)))
    assert r.status == 502
    assert b"upstream_unreachable" in r.body


def test_first_frame_timeout(base_url):
    t = RealHttpTransport()
    r = t.send(_req(base_url, "/slow-head",
                    relay.TimeoutBudget(connect=2, first_frame=0.2, idle=0.2, total=5)))
    assert r.status == 502 and b"upstream_unreachable" in r.body


def test_idle_timeout_keeps_read_frames(base_url):
    t = RealHttpTransport()
    r = t.send(_req(base_url, "/stall",
                    relay.TimeoutBudget(connect=2, first_frame=0.5, idle=0.2, total=5)))
    # 流式中途超时：关闭连接、已读帧保留——只含第一帧。
    assert r.status == 200
    assert r.body.count(b"\"content\":\"A\"") == 1
    assert r.chunks and SSE_FRAME in r.chunks


def test_stream_total_budget_keeps_read_frames(base_url):
    t = RealHttpTransport()
    r = t.send(_req(base_url, "/long-stream",
                    relay.TimeoutBudget(connect=2, first_frame=0.5, idle=0.5, total=0.5)))
    assert r.status == 200
    assert 1 <= r.body.count(b"\"content\":\"A\"") < 20  # 总预算截断但保留已读帧
    assert r.chunks


def test_non_stream_total_timeout_discards_partial(base_url):
    t = RealHttpTransport()
    r = t.send(_req(base_url, "/slow-body",
                    relay.TimeoutBudget(connect=2, total=0.4)))
    # 非流式超时：截断 JSON 绝不回放，归一 502。
    assert r.status == 502 and b"upstream_unreachable" in r.body


def test_stream_connection_reset_keeps_read_frames(base_url):
    t = RealHttpTransport()
    r = t.send(_req(base_url, "/rst",
                    relay.TimeoutBudget(connect=2, first_frame=0.5, idle=2.0, total=5)))
    # 断连类中断与超时类同权（契约 :543「中断不分种类」）：关连接、已读帧保留。
    assert r.status == 200
    assert r.body.count(b"\"content\":\"A\"") == 1
    assert r.chunks and SSE_FRAME in r.chunks


def test_stream_reset_before_frames_still_unreachable(base_url):
    # 首帧前断连不许误保成 200 空壳（buf 无帧 → 仍归一 502，「502 只在
    # 未发出响应字节前」边界不变）。
    t = RealHttpTransport()
    r = t.send(_req(base_url, "/rst-now",
                    relay.TimeoutBudget(connect=2, first_frame=0.5, idle=2.0, total=5)))
    assert r.status == 502 and b"upstream_unreachable" in r.body
