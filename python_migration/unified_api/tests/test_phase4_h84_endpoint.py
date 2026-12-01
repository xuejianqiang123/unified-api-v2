"""H8-4 钉 2 端点级补测（契约 §1.7 补钉 :543 / 实现注记 :681 / 覆盖登记 :693，Phase 4 验收面 2）。

机械纪律锚点：
- 判据（契约原文）：「已读帧含内容帧后中断 → 200 保帧直出、状态不回改」——:543
  「已转发过帧后的**中断/空尾**沿『流式中途超时』路径（关连接、已读帧保留）、状态码不回改」，
  **中断不分种类**；本文件走 /api/panel/test 全链（真 socket 上游 + RealHttpTransport +
  chat_core + gateway）覆盖三组合：①帧间 idle 超时中断 ②总预算截断中断 ③连接断（RST）中断，
  均在已读帧**含内容帧**后发生；
- 对照组（负侧，:681 实现边缘登记）：已读帧**不含内容帧**（role-only）即中断 → 归空流 502
  （边界条件「502 只在未发出响应字节前」成立面）；
- 断言值全部取自契约判据（Spec :543/:693），**不取运行结果**——实现不符即缺陷，
  不许改期望值凑绿（测试作弊红线）；
- 预算注：端点流式预算为契约定案值（5/30/60/300，test_stream_budget_shape 锁形）；
  超时类组合以 monkeypatch 缩短 TimeoutBudget.stream() 触发同类路径（钉行为不钉值），
  连接断组合同样限 total=5 防挂死（RST 0.2s 内到达，不依赖超时机制）；
- 真 socket 短命夹具（127.0.0.1:0 随机端口，用完即关），与 8931/8932 演示夹具零接触；
- 状态不回改双面断言：HTTP 状态 200 + 流水行 status 200（:681「状态不回改」含记账口径）。
"""
from __future__ import annotations

import json
import socket
import struct
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import prod_config, prod_gateway, relay  # noqa: E402
from python_migration.unified_api.panel.audit import AuditLog  # noqa: E402
from python_migration.unified_api.panel.gate import build_panel_state  # noqa: E402
from python_migration.unified_api.panel.session import SessionStore  # noqa: E402
from python_migration.unified_api.prod_transport import RealHttpTransport  # noqa: E402
from python_migration.unified_api.testkit import ReadOnlyOsFS  # noqa: E402

_PW = "pw-good-123"
_MSG = [{"role": "user", "content": "H84-SENTINEL-9d02"}]

FRAME_A = (b'data: {"id":"c1","object":"chat.completion.chunk","model":"glm-5.3-real",'
           b'"choices":[{"index":0,"delta":{"content":"A"},"finish_reason":null}]}\n\n')
ROLE_ONLY_FRAME = (b'data: {"id":"c1","object":"chat.completion.chunk","model":"glm-5.3-real",'
                   b'"choices":[{"index":0,"delta":{"role":"assistant","content":""},'
                   b'"finish_reason":null}]}\n\n')


class FakeActivity:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def record(self, **kw) -> None:
        self.rows.append(kw)


class ReadOnlyFsMem:
    def exists(self, path): return False

    def read_bytes(self, path): return b"{}"


def _make_handler(scenario: str):
    class _H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):  # 静默测试服务日志
            pass

        def do_POST(self):  # noqa: N802
            self.do_GET()

        def do_GET(self):  # noqa: N802
            if scenario == "stall":
                # 发一帧内容后停摆：帧间 idle（0.25s）超时中断，已读帧应保留。
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(FRAME_A)
                self.wfile.flush()
                time.sleep(1.2)
            elif scenario == "long":
                # 每 0.1s 一帧 ×30：总预算（0.6s）截断中断，已读帧应保留。
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for _ in range(30):
                    self.wfile.write(FRAME_A)
                    self.wfile.flush()
                    time.sleep(0.1)
            elif scenario == "rst":
                # 发一帧内容并确保客户端读走后 RST：连接断中断，已读帧应保留。
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(FRAME_A)
                self.wfile.flush()
                time.sleep(0.2)
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                           struct.pack("ii", 1, 0))
                self.connection.close()
            elif scenario == "role_stall":
                # 仅 role 帧（无内容帧）后停摆：中断时已读帧不含内容帧 → 归空流 502（对照组）。
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(ROLE_ONLY_FRAME)
                self.wfile.flush()
                time.sleep(1.2)

    return _H


@contextmanager
def _serve(scenario: str):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(scenario))
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def _make_real(tmp_path, base_url):
    transport = RealHttpTransport()
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test-key",
        "aliases": {"glm-5.3": {"providers": ["trae"], "model": "glm-5.3-real"}},
        "providers": {"trae": {"enabled": True, "base_url": base_url}},
        "panel": {"enabled": True, "auth": "admin:" + _PW},
    }).encode()
    cfg = prod_config.load_prod_config(raw)
    client = relay.Client(
        relay.Pool(relay.Options(state_file=""), clock=FakeClock(),
                   state={"endpoints": []}), transport=transport)
    activity = FakeActivity()
    state = build_panel_state(cfg, base=tmp_path, audit=AuditLog(tmp_path / "admin_audit.log"),
                              now=lambda: 1_000_000.0,
                              store=SessionStore(now=lambda: 1_000_000.0))
    app = prod_gateway.build_prod_app(cfg, client, ReadOnlyFsMem(),
                                      trae_transport=transport, panel_state=state,
                                      activity_log=activity)
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    return c, activity


def _login(c: TestClient):
    return c.post("/api/panel/login", json={"username": "admin", "password": _PW})


def _post(c: TestClient, body):
    return c.post("/api/panel/test", json=body)


def _short_budget(monkeypatch, *, idle: float, total: float) -> None:
    monkeypatch.setattr(
        relay.TimeoutBudget, "stream",
        classmethod(lambda cls: relay.TimeoutBudget(connect=2, first_frame=2,
                                                    idle=idle, total=total)))


# ------------------------------------------------------------------ 三组合：含内容帧后中断 ------------------------------------------------------------------
def test_h84_idle_timeout_after_content_frames_keeps_200(tmp_path, monkeypatch):
    # 组合①：帧间 idle 超时中断 → 200 保帧直出、状态不回改（契约 :543/:693）。
    _short_budget(monkeypatch, idle=0.25, total=5)
    with _serve("stall") as base_url:
        c, act = _make_real(tmp_path, base_url)
        assert _login(c).status_code == 200
        r = _post(c, {"model": "glm-5.3", "messages": _MSG, "stream": True})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert '"content":"A"' in r.text  # 保帧直出：已读内容帧原样到达
    assert '"ok":false' not in r.text  # 不落失败信封
    assert act.rows[-1]["status"] == 200  # 状态不回改（流水记账同口径）


def test_h84_total_budget_cut_after_content_frames_keeps_200(tmp_path, monkeypatch):
    # 组合②：总预算截断中断 → 200 保帧直出、状态不回改（契约 :543/:693）。
    _short_budget(monkeypatch, idle=1.0, total=0.6)
    with _serve("long") as base_url:
        c, act = _make_real(tmp_path, base_url)
        assert _login(c).status_code == 200
        r = _post(c, {"model": "glm-5.3", "messages": _MSG, "stream": True})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    # 保帧直出且为部分帧：至少 1 帧、少于上游总发送量（截断前已读部分保留）。
    assert 1 <= r.text.count('"content":"A"') < 30
    assert '"ok":false' not in r.text
    assert act.rows[-1]["status"] == 200


def test_h84_connection_break_after_content_frames_keeps_200(tmp_path, monkeypatch):
    # 组合③：连接断（RST）中断 → 200 保帧直出、状态不回改。
    # 判据（契约 :543）：「中断」不分种类，沿『流式中途超时』路径（关连接、已读帧保留）；
    # :693 登记「已读帧含内容帧后中断 → 200 保帧直出、状态不回改」无中断种类限定。
    _short_budget(monkeypatch, idle=2.0, total=5)
    with _serve("rst") as base_url:
        c, act = _make_real(tmp_path, base_url)
        assert _login(c).status_code == 200
        r = _post(c, {"model": "glm-5.3", "messages": _MSG, "stream": True})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert '"content":"A"' in r.text  # 已读内容帧必须保留（连接断不许吞帧）
    assert '"ok":false' not in r.text
    assert act.rows[-1]["status"] == 200


# ------------------------------------------------------------------ 对照组：不含内容帧即中断 ------------------------------------------------------------------
def test_h84_interrupt_without_content_frames_maps_empty_stream_502(tmp_path, monkeypatch):
    # 负侧对照（:681 实现边缘登记）：中断时已读帧不含内容帧（role-only 即断）→ 归空流 502。
    # 与组合①-③ 成对构成 H8-4 判别面：含内容帧→200 保帧；不含→502 空流。
    _short_budget(monkeypatch, idle=0.25, total=5)
    with _serve("role_stall") as base_url:
        c, act = _make_real(tmp_path, base_url)
        assert _login(c).status_code == 200
        r = _post(c, {"model": "glm-5.3", "messages": _MSG, "stream": True})
    assert r.status_code == 502
    d = r.json()
    assert d["ok"] is False and d["error"]["code"] == "upstream_error"
    assert "空 SSE 流" in d["error"]["message"]  # 空流归类文案（v1.5.3 裁定 2 同源）
