"""生产模式真实 HTTP transport（stdlib urllib，零第三方依赖）。

与 relay.FakeTransport 同构的 ``send(Request)->Response`` 接口，生产时注入
relay.Client / QuotaClient，替换测试替身。真实上游默认 127.0.0.1:8000
（trae2api，OpenAI 兼容），来自 config.providers.trae.base_url。

硬约束：
- 响应头剔除逐跳头，Authorization 只发给上游、绝不记录；
- SSE 按 data 帧切成 chunks，交给门闩逐帧首字节提交；
- 连接/读超时显式设置，异常归一为 transport_error，由 relay.Client 记为 transient。
"""
from __future__ import annotations

import urllib.error
import urllib.request
from typing import Any

from python_migration.unified_api import relay

__all__ = ["RealHttpTransport", "split_sse_chunks"]

_HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailer", "transfer-encoding", "upgrade", "content-length"}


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

    def send(self, req: relay.Request) -> relay.Response:
        self.calls.append({"url": req.url, "method": req.method})  # 无 token、无 body
        headers = {k: v for k, v in req.headers.items() if k.lower() not in _HOP_BY_HOP}
        upstream = urllib.request.Request(
            req.url, data=req.body if req.method.upper() != "GET" else None,
            headers=headers, method=req.method.upper(),
        )
        try:
            with urllib.request.urlopen(upstream, timeout=self.timeout_seconds) as resp:
                body = resp.read()
                raw_headers: dict[str, list[str]] = {}
                for k, v in resp.headers.items():
                    if k.lower() in _HOP_BY_HOP:
                        continue
                    raw_headers.setdefault(k, []).append(v)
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
            msg = ('{"error":{"message":"upstream_unreachable","type":"transport_error",'
                   '"code":"upstream_unreachable"}}').encode()
            return relay.Response(status=502, body=msg,
                                  headers={"Content-Type": ["application/json"]})
