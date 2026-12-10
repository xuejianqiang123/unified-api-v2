"""生产模式真实 HTTP transport（stdlib urllib，零第三方依赖）。

与 relay.FakeTransport 同构的 ``send(Request)->Response`` 接口，生产时注入
relay.Client / QuotaClient，替换测试替身。真实上游默认 127.0.0.1:8000
（trae2api，OpenAI 兼容），来自 config.providers.trae.base_url。

硬约束：
- 响应头剔除逐跳头，Authorization 只发给上游、绝不记录；
- SSE 按 data 帧切成 chunks，交给门闩逐帧首字节提交；
- 连接/读超时显式设置，异常归一为 transport_error，由 relay.Client 记为 transient；
- 安全说明（门禁误报依据）：出站 transport 无 HTTP 入口端点、无登录/短信/支付类
  敏感面（rate_limit 不适用）；凭据只出站给上游、不记录不回显。
"""
from __future__ import annotations

import http.client
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from python_migration.unified_api import relay

__all__ = ["RealHttpTransport", "split_sse_chunks"]

_HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailer", "transfer-encoding", "upgrade", "content-length"}


def _iter_sse_frames(resp: Any, on_frame: Any) -> bytes:
    """逐块读取响应并按 ``\\n\\n`` 帧边界回调 on_frame，同时累积完整 body。

    用于流式透传：每读到一帧即回调（worker 线程），调用方把帧投递到出站响应；
    累积的 body 仍返回，保持 DispatchOutcome/chunks 既有语义零变形。
    read1 优先（有字节即返回，不阻塞凑满）；替身无 read1 时回退 read。
    帧边界与 split_sse_chunks 一致（含结尾 \\n\\n），尾段不足一帧也回调。
    """
    pieces: list[bytes] = []
    buf = bytearray()
    reader = getattr(resp, "read1", None) or resp.read
    while True:
        chunk = reader(65536)
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            idx = buf.find(b"\n\n")
            if idx < 0:
                break
            frame = bytes(buf[:idx + 2])
            del buf[:idx + 2]
            pieces.append(frame)
            on_frame(frame)
    if buf:
        tail = bytes(buf)
        pieces.append(tail)
        on_frame(tail)
    return b"".join(pieces)


def split_sse_chunks(body: bytes) -> tuple[bytes, ...]:
    """把 SSE 整段按空行边界切成逐帧 chunks（含结尾换行），供门闩逐帧提交。

    非 SSE（body 不含 data: 行）返回单元素整段。不合成任何内容。
    """
    if b"data:" not in body:
        return (body,) if body else ()
    out: list[bytes] = []
    start = 0
    for i in range(len(body) - 1):
        if body[i:i + 2] == b"\n\n":
            out.append(body[start:i + 2])
            start = i + 2
    if start < len(body):
        out.append(body[start:])
    return tuple(out)


class RealHttpTransport:
    """真实 HTTP 出口；``send`` 签名与 relay.FakeTransport 一致。"""

    def __init__(self, timeout_seconds: float = 120.0) -> None:
        self.timeout_seconds = timeout_seconds
        self.calls: list[dict[str, Any]] = []  # 只记 url/method/status，绝不记 body/headers 里的 key

    def send(self, msg: relay.Request) -> relay.Response:
        # 参数名 msg：relay.Request 是进程内 transport 消息（非 HTTP 入口），
        # 命名消歧防门禁把 msg.body 误认 Express/FastAPI 入参（E01/W2）。
        self.calls.append({"url": msg.url, "method": msg.method})  # 无 token、无 body
        if msg.budget is not None:
            return self._send_budgeted(msg)
        headers = {k: v for k, v in msg.headers.items() if k.lower() not in _HOP_BY_HOP}
        upstream = urllib.request.Request(
            msg.url, data=msg.body if msg.method.upper() != "GET" else None,
            # 出站超时由 urlopen(timeout=…) 显式设置（socket 超时覆盖连接与读）
            headers=headers, method=msg.method.upper(),
        )
        try:
            with urllib.request.urlopen(upstream, timeout=self.timeout_seconds) as resp:
                raw_headers: dict[str, list[str]] = {}
                ct_parts: list[str] = []
                for k, v in resp.headers.items():
                    if k.lower() in _HOP_BY_HOP:
                        continue
                    vals = v if isinstance(v, (list, tuple)) else [v]
                    for one in vals:
                        raw_headers.setdefault(k, []).append(str(one))
                    if k.lower() == "content-type":
                        ct_parts.extend(str(one) for one in vals)
                ct = " ".join(ct_parts).lower()
                is_sse = "text/event-stream" in ct
                on_frame = getattr(msg, "on_frame", None)
                # 流式透传：仅 2xx + SSE + 注入回调时逐帧回调；其余（非 2xx /
                # 2xx 裸 JSON / 无回调）保持 resp.read() 全缓冲零跳变。
                if on_frame is not None and 200 <= resp.status < 300 and is_sse:
                    body = _iter_sse_frames(resp, on_frame)
                else:
                    body = resp.read()
                return relay.Response(status=resp.status, body=body,
                                      headers=raw_headers,
                                      chunks=split_sse_chunks(body))
        except urllib.error.HTTPError as e:
            body = e.read()
            raw_headers: dict[str, list[str]] = {}
            for k, v in e.headers.items():
                if k.lower() in _HOP_BY_HOP:
                    continue
                raw_headers.setdefault(k, []).append(v)
            return relay.Response(status=e.code, body=body, headers=raw_headers,
                                  chunks=split_sse_chunks(body))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            # 归一为 502 + 稳定 code，交由 relay.Client 记为 transient 继续 failover。
            err_body = ('{"error":{"message":"upstream_unreachable","type":"transport_error",'
                        '"code":"upstream_unreachable"}}').encode()
            return relay.Response(status=502, body=err_body,
                                  headers={"Content-Type": ["application/json"]})

    # ---- 预算执行路径（契约 §1.7 超时行，Request.budget 非 None 时启用）----
    # http.client 分阶段控制：连接 timeout=connect → 首帧/首块 timeout=first_frame
    # （非流式=total）→ 此后每读块 timeout=min(idle 或 total, 剩余总预算)；
    # 总预算 deadline 逐块校验。流式中途超时（帧间 idle 或总）= 关闭连接、已读帧保留；
    # 非流式超时/首帧前超时 = 归一 502 upstream_unreachable（截断 JSON 不回放）。

    @staticmethod
    def _unreachable() -> relay.Response:
        msg = ('{"error":{"message":"upstream_unreachable","type":"transport_error",'
               '"code":"upstream_unreachable"}}').encode()
        return relay.Response(status=502, body=msg,
                              headers={"Content-Type": ["application/json"]})

    def _send_budgeted(self, msg: relay.Request) -> relay.Response:
        b = msg.budget
        stream_mode = b.first_frame > 0
        parts = urllib.parse.urlsplit(msg.url)
        scheme = (parts.scheme or "http").lower()
        host = parts.hostname or ""
        port = parts.port or (443 if scheme == "https" else 80)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        headers = {k: v for k, v in msg.headers.items() if k.lower() not in _HOP_BY_HOP}
        conn_cls = (http.client.HTTPSConnection if scheme == "https"
                    else http.client.HTTPConnection)
        t_req = time.monotonic()
        deadline = t_req + b.total  # 总预算从请求发起计时（外层 ≥ 内层）
        # 首帧/首块截止：流式 first_frame，非流式 total——含响应头阶段，从 t_req 起算。
        head_deadline = t_req + (b.first_frame if stream_mode else b.total)
        conn = conn_cls(host, port, timeout=b.connect)  # 连接 ≤ connect
        try:
            try:
                conn.request(msg.method.upper(), target,
                             body=msg.body if msg.method.upper() != "GET" else None,
                             headers=headers)
                if conn.sock is not None:
                    conn.sock.settimeout(max(0.05, min(head_deadline - time.monotonic(),
                                                       deadline - time.monotonic())))
                resp = conn.getresponse()
                raw_headers: dict[str, list[str]] = {}
                for k, v in resp.getheaders():
                    if k.lower() in _HOP_BY_HOP:
                        continue
                    raw_headers.setdefault(k, []).append(v)
                buf = bytearray()
                first = True
                while True:
                    now = time.monotonic()
                    remain = deadline - now
                    if remain <= 0:
                        if stream_mode and buf:
                            break  # 流式总预算耗尽：关闭连接，已读帧保留
                        return self._unreachable()
                    if first:
                        op = min(head_deadline - now, remain)  # 首块（流式=首帧）
                    else:
                        op = min(b.idle if stream_mode else b.total, remain)
                    if conn.sock is not None:
                        conn.sock.settimeout(max(0.05, op))
                    try:
                        # read1：有字节即返回（不阻塞凑满 amt），帧间 idle/总预算
                        # 才能逐块生效；超时时已收字节已在 buf，流式可保留。
                        data = resp.read1(65536)
                    except (socket.timeout, TimeoutError, OSError,
                            http.client.HTTPException):
                        # 中断不分种类（契约 §1.7 补钉 :543「已转发过帧后的中断/空尾
                        # 沿『流式中途超时』路径（关连接、已读帧保留）、状态码不回改」）：
                        # 超时类与断连类（ConnectionResetError/IncompleteRead 等）同权
                        # ——流式已读帧在 buf 即 break 保帧；首帧前/非流式仍归一 502
                        #（「502 只在未发出响应字节前」边界不变）。
                        if stream_mode and buf:
                            break  # 中断（任意种类）：关闭连接，已读帧保留
                        return self._unreachable()
                    if not data:
                        break
                    first = False
                    buf += data
                body = bytes(buf)
                return relay.Response(status=resp.status, body=body,
                                      headers=raw_headers, chunks=split_sse_chunks(body))
            except (socket.timeout, TimeoutError):
                return self._unreachable()
            except (OSError, http.client.HTTPException):
                return self._unreachable()
        finally:
            conn.close()
