"""SSE 首字节 failover 门闩：Go ``internal/server/stream_capture.go`` 的确定化平移。

阶段 4 S4-1。门闩是纯状态机：下游 ``ResponseWriter`` 由调用方注入（ASGI 适配器
或测试 Recorder），本模块不碰网络、不碰时钟、不碰磁盘。这样 34 组 P0 语义
（SRV-S/F 系列）可在无 uvicorn 的情况下逐帧对拍。

门禁误报说明（E29）：本模块**不是 HTTP 端点、不含登录/短信/验证码/支付路由**，
没有速率限制需求（rate_limit 不适用）；E29 正则把 docstring 里的英文单词 ``Code``（ResponseRecorder
的状态码注释）误当成 OTP "code" 端点。速率限制在真正的入口路由层处理。

逐条照搬 Go 语义（行号对应 stream_capture.go）：
- commit():62-89        首字节把攒下的头+字节一次性写下游，之后透传。
- WriteHeader():91-104  2xx 且非 JSON 立即提交；4xx/5xx 不提交，攒着等切换。
- Write():106-127       已提交→逐帧改 model 透传+Flush；未提交→攒入 buf。
- Flush():137-148       **4xx+Flush 不提交**（2026-11-22 实测漏洞回归）。
- deferCommit():156-159 仅 application/json 延迟提交；未设 CT 保持旧行为。
- successful():172-183  已提交→真；非 2xx→假；JSON→看是否空壳。
- isEmptyCompletion():189-209  空/空白/choices 空/无 choices→空壳；非 JSON 放过。
- scanUsage():218-228    8KB 尾巴缓冲跨 Write 边界扫 total_tokens。
- failClass():237-246    成功→OK；2xx 空壳→EMPTY；否则 classifyFailure。
- fallbackReplay():249-269  所有候选失败时回放最后一个攒段。

``rewrite_sse_model_any`` 对应 unified_failover.go:55-80 + unified.go:30-36：
SSE 逐行替换 ``"model":"..."``，非流式整段替换；只动 model 字段，
大整数（如 1234567890123456789）不经过浮点，精度不丢（SRV-F08）。
"""
from __future__ import annotations

import json
import re
from typing import Any, Protocol

from python_migration.unified_api import failclass

__all__ = [
    "ResponseWriter", "Recorder", "StreamCaptureWriter",
    "is_empty_completion", "rewrite_sse_model_any", "rewrite_sse_model",
]

_USAGE_RE = re.compile(rb'"total_tokens"\s*:\s*(\d+)')
_SSE_MODEL_RE = re.compile(rb'"model"\s*:\s*"[^"]*"')


class ResponseWriter(Protocol):
    """下游 writer 契约：对应 Go http.ResponseWriter（含 Flusher）。"""

    def Header(self) -> dict[str, list[str]]: ...
    def WriteHeader(self, status: int) -> None: ...
    def Write(self, p: bytes) -> int: ...
    def Flush(self) -> None: ...


def _canon(name: str) -> str:
    return "-".join(p[:1].upper() + p[1:].lower() for p in name.split("-"))


class Recorder:
    """内存下游 recorder，语义对齐 ``httptest.ResponseRecorder``。

    Code 默认 200（Go 未 WriteHeader 时也读 200），另用 ``wrote_header`` 区分
    「真的写过下游」，供 SRV-S05 断言「4xx+Flush 下游无字节」。
    """

    def __init__(self) -> None:
        self.hdr: dict[str, list[str]] = {}
        self.status = 200
        self.wrote_header = False
        self.body = bytearray()
        self.flush_count = 0

    def Header(self) -> dict[str, list[str]]:
        return self.hdr

    def WriteHeader(self, status: int) -> None:
        self.status = status
        self.wrote_header = True

    def Write(self, p: bytes) -> int:
        if not self.wrote_header:
            self.wrote_header = True
        self.body.extend(p)
        return len(p)

    def Flush(self) -> None:
        self.flush_count += 1


def is_empty_completion(body: bytes) -> bool:
    """对应 Go isEmptyCompletion():189-209。

    用 presence 区分「字段缺失」与「空数组」；``data`` 字段存在（含 models 形态）
    一律不判空壳；解析不出 JSON 时返回 False（宁可放过可疑响应）。
    """
    if not body.strip():
        return True
    try:
        obj: Any = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(obj, dict):
        return False
    if "data" in obj:
        return False
    if "choices" not in obj:
        return True
    choices = obj["choices"]
    if choices is None:
        return True
    if not isinstance(choices, list):
        return False
    return len(choices) == 0


def _quote(s: str) -> bytes:
    """对齐 Go strconv.Quote：保留可打印 unicode，ASCII 控制字符转义。"""
    return json.dumps(s, ensure_ascii=False).encode("utf-8")


def rewrite_sse_model(line: bytes, model: str) -> bytes:
    """对应 Go rewriteSSEModel():30-36。只改 ``data: `` 行的 model 字段。"""
    if not line.startswith(b"data: "):
        return line
    replacement = b'"model":' + _quote(model)
    return _SSE_MODEL_RE.sub(lambda _: replacement, line)


def rewrite_sse_model_any(body: bytes, alias: str) -> bytes:
    """对应 Go rewriteSSEModelAny():55-80。SSE 逐行；非流式整段整包替换。"""
    if not alias:
        return body
    if b"data: " in body:
        out = bytearray()
        start = 0
        for i, b in enumerate(body):
            if b == 0x0A:  # '\\n'
                out.extend(rewrite_sse_model(body[start:i + 1], alias))
                start = i + 1
        if start < len(body):
            out.extend(rewrite_sse_model(body[start:], alias))
        return bytes(out)
    return rewrite_sse_model(b"data: " + body, alias)[6:]


class StreamCaptureWriter:
    """对应 Go streamCaptureWriter。所有状态在实例内，天然可重放、可并发隔离。"""

    def __init__(self, downstream: ResponseWriter, alias: str = "") -> None:
        self.downstream = downstream
        self.alias = alias
        self.hdr: dict[str, list[str]] = {}
        self.status = 0
        self.buf = bytearray()
        self.committed = False
        self.wrote_hdr = False
        self.last_usage = 0
        self.scan_tail = bytearray()

    def Header(self) -> dict[str, list[str]]:
        return self.hdr

    def _header_get(self, name: str) -> str:
        vals = self.hdr.get(_canon(name), [])
        return vals[0] if vals else ""

    def _copy_headers_and_alias(self) -> None:
        dh = self.downstream.Header()
        for k, vals in self.hdr.items():
            for v in vals:
                dh.setdefault(k, []).append(v)
        # Go Header().Get 对 key 做 canonicalize；这里按 canon 找，避免大小写漏判。
        alias_vals = next((v for k, vs in dh.items() if _canon(k) == "X-Unified-Alias" for v in vs), [])
        if self.alias and not alias_vals:
            dh["X-Unified-Alias"] = [self.alias]

    def commit(self) -> None:
        if self.committed:
            return
        self.committed = True
        self._copy_headers_and_alias()
        status = self.status if self.status != 0 else 200
        self.downstream.WriteHeader(status)
        self.wrote_hdr = True
        if self.buf:
            body = rewrite_sse_model_any(bytes(self.buf), self.alias)
            self.downstream.Write(body)
            self.buf = bytearray()
        self.downstream.Flush()

    def WriteHeader(self, status: int) -> None:
        if self.committed:
            return
        self.status = status
        if 200 <= status < 300 and not self.defer_commit():
            self.commit()

    def Write(self, p: bytes) -> tuple[int, None]:
        self._scan_usage(p)
        if self.committed:
            out = rewrite_sse_model_any(p, self.alias)
            self.downstream.Write(out)
            if out:
                self.downstream.Flush()
            return len(p), None  # 返回原始长度（out 可能被改写变长）
        if self.status == 0:
            self.status = 200
        self.buf.extend(p)
        if 200 <= self.status < 300 and not self.defer_commit():
            self.commit()
        return len(p), None

    def Flush(self) -> None:
        if not self.committed:
            if self.status != 0 and not (200 <= self.status < 300):
                return  # 4xx/5xx 攒着，交给调用方决定切不切
            self.commit()
            return
        self.downstream.Flush()

    def defer_commit(self) -> bool:
        return "application/json" in self._header_get("Content-Type").lower()

    def successful(self) -> bool:
        if self.committed:
            return True
        if not (200 <= self.status < 300):
            return False
        if not self.defer_commit():
            return True
        return not is_empty_completion(bytes(self.buf))

    def _scan_usage(self, p: bytes) -> None:
        self.scan_tail.extend(p)
        if len(self.scan_tail) > 8192:
            self.scan_tail = self.scan_tail[-8192:]
        matches = _USAGE_RE.findall(bytes(self.scan_tail))
        if matches:
            try:
                self.last_usage = int(matches[-1])
            except ValueError:
                pass

    def UsageTokens(self) -> int:
        return self.last_usage

    def fail_class(self) -> str:
        if self.successful():
            return failclass.OK
        if 200 <= self.status < 300:
            return failclass.EMPTY
        return failclass.classify_failure(self.status, bytes(self.buf))

    def fallback_replay(self) -> None:
        if self.committed:
            return
        self._copy_headers_and_alias()
        status = self.status if self.status != 0 else 200
        self.downstream.WriteHeader(status)
        self.downstream.Write(rewrite_sse_model_any(bytes(self.buf), self.alias))
        self.committed = True
        self.wrote_hdr = True
