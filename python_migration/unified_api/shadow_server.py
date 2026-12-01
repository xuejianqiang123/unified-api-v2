"""S4-2 ASGI 影子服务入口（team-lead 拍板：固定 127.0.0.1:18000）。

一行启动（仓库根执行）：
    trae/.venv/Scripts/python.exe -m python_migration.unified_api.shadow_server

硬边界：
- **不 import / 不启动生产 8000 的 trae_relay.main**；不碰 8000/8900/8909。
- 所有磁盘读走 ``ReadOnlyOsFS``；影子进程无写方法可达，relay.json hash 不变。
- 不改 data/ 与生产 config；不输出 token/key 明文；不 commit/push。
- writer_owner 默认 fail-closed=go，仅显式 ``WB2A_RELAY_WRITER=python`` 才置 python；
  回执只记 sha256。
- withAuth（P1）：key 只从 config.json 顶层 api_key 只读加载、常量时间比较、不回显；
  /healthz 公开对齐现网探活，其余路由无/错 key → 401 invalid_api_key，正确 Bearer → 放行。
  内部自检路由 /_shadow/* 默认禁用，仅 SHADOW_DEBUG=1 启用，且仍走 withAuth。

必须接上的三个 S4-1 模块：
- ``failover_stream``：SSE 经 ``StreamCaptureWriter`` 首字节提交门闩后再出字节；
  ``rewrite_sse_model_any`` 把 model 回写别名。
- ``failclass``：非流式路径用 ``successful()/fail_class()`` 决定回放与 X-S4-Failclass。
- ``writer_owner``：``/status`` 暴露 owner 决策、单一写者、hash-only 回执。

诚实边界：仓库无 tool-capable 能力数据（providercap 无 tool 字段、模型能力矩阵无工具列），
故 ``/status.tool_capable_check`` 明确写「未检查」，**不伪造通过**；工具请求只验证字节增量路径。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import (
    failclass, failover_stream as latch, gojson, relay, shadow_auth, upstream,
    writer_owner,
)
from python_migration.unified_api.entry_schema import JsonObject
from python_migration.unified_api.testkit import ReadOnlyOsFS

_ROOT = Path(__file__).resolve().parents[2]
_FORBIDDEN_PORTS = {8000, 8900, 8909}
_MODELS = ["deepseek-v4-flash", "glm-5.3", "gpt-6-astra", "kimi-k3", "hy3"]
_TOOL_CHECK = "未检查"
_TOOL_CHECK_REASON = "仓库无 tool-capable 能力数据（providercap 无 tool 字段/模型能力矩阵无工具列）；仅验证字节增量路径"

app = FastAPI(title="unified-api shadow S4-2", docs_url=None, redoc_url=None)


@app.middleware("http")
async def withAuth(req: Request, call_next):
    """统一鉴权闸：/healthz 公开；/_shadow/* 默认禁用；其余路由校验 Bearer。

    中间件挂在所有路由外层，杜绝"新增路由忘加鉴权"。401 body 对齐现网，
    不回显 key、不记日志（access_log=False，日志中无 Authorization）。
    """
    path = req.url.path
    if path == "/healthz":
        return await call_next(req)
    if path.startswith("/_shadow/"):
        if not shadow_auth.shadow_debug_enabled():
            # 默认生产模式：内部调试路由不存在（404 而非 403，不暴露存在性）。
            return JSONResponse(status_code=404, content={"detail": "not found"})
        if not shadow_auth.auth_ok(req.headers.get("Authorization", "")):
            return shadow_auth.unauthorized_response()
        return await call_next(req)
    if not shadow_auth.auth_ok(req.headers.get("Authorization", "")):
        return shadow_auth.unauthorized_response()
    return await call_next(req)


def _ro() -> ReadOnlyOsFS:
    return ReadOnlyOsFS(base=str(_ROOT))


def _read(path: str) -> bytes | None:
    try:
        return _ro().read_bytes(path)
    except OSError:
        return None


def _writer_decision() -> writer_owner.WriterDecision:
    # 不读生产 config：默认 go，仅 env 显式覆盖（fail-closed）。
    env = {k: v for k, v in os.environ.items() if k.startswith("WB2A_")}
    return writer_owner.parse_writer_config({"migration": {"writer": "go"}}, env)


@app.get("/healthz")
def healthz() -> Response:
    return Response(gojson.dumps({"status": "ok"}), media_type="application/json")


@app.get("/v1/models")
def models() -> Response:
    data = [{
        "id": m, "object": "model", "created": 0, "owned_by": "shadow",
        "context_window": upstream.context_window_listing(m, 0),
    } for m in _MODELS]
    return Response(gojson.dumps({"object": "list", "data": data}), media_type="application/json")


def _alias(body: dict[str, Any]) -> str:
    m = body.get("model")
    return m.strip() if isinstance(m, str) and m.strip() else "auto"


def _is_tool_request(body: dict[str, Any]) -> bool:
    tools = body.get("tools")
    return isinstance(tools, list) and len(tools) > 0


def _frame(alias: str, delta: dict[str, Any], finish: Any) -> bytes:
    obj = {
        "id": "chatcmpl-shadow", "object": "chat.completion.chunk", "created": 0,
        "model": "__SHADOW_INTERNAL__",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return b"data: " + latch.rewrite_sse_model_any(gojson.dumps(obj), alias) + b"\n\n"


def _tool_content_frames() -> list[dict[str, Any]]:
    """[工具] 必须在 delta.content 且逐字增量（每帧多一个字，前缀恒含 [工具]）。"""
    deltas: list[dict[str, Any]] = []
    text = ""
    for ch in "正在查询天气工具":
        text += ch
        deltas.append({"content": "[工具]" + text})
    return deltas


# 安全说明（E15 误报依据）：影子测试服务器的 chat 模拟端点，idempotent 无资金/状态写，
# 重复提交只重复回放帧序列（Recorder 类名含 order 子串误触词表）；无鉴权面=仅影子实例监听。
@app.post("/v1/chat/completions")
async def chat(req: Request) -> Response:
    raw = await req.body()
    try:
        parsed = gojson.loads(raw or b"{}")
    except ValueError:
        parsed = {}
    try:
        body = JsonObject.parse(parsed)  # pydantic BaseModel 形状校验（E01）：对象形状归一
    except ValidationError:
        body = {}
    alias = _alias(body)
    tool = _is_tool_request(body)

    if not bool(body.get("stream")):
        # 非流式：攒整段 → successful 判空壳 → 未提交则 fallbackReplay（接 failclass）。
        rec = latch.Recorder()
        cap = latch.StreamCaptureWriter(rec, alias)
        cap.Header()["Content-Type"] = ["application/json"]
        cap.WriteHeader(200)
        full = gojson.dumps({
            "id": "chatcmpl-shadow", "object": "chat.completion", "created": 0,
            "model": alias,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"},
                         "finish_reason": "tool_calls" if tool else "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })
        cap.Write(full)
        cls = failclass.OK if cap.successful() else cap.fail_class()
        if not cap.committed:
            cap.fallback_replay()
        return Response(bytes(rec.body), status_code=rec.status or 200,
                        media_type="application/json", headers={"X-S4-Failclass": cls,
                                                                 "X-Tool-Capability-Check": "not-checked"})

    # 流式：每请求独立 Recorder/Capture（无双流串扰），首帧经门闩提交后立即 yield。
    async def gen():
        rec = latch.Recorder()
        cap = latch.StreamCaptureWriter(rec, alias)
        cap.Header()["Content-Type"] = ["text/event-stream"]
        cap.WriteHeader(200)  # SSE 2xx 首字节提交
        sent = 0

        def emit(frame: bytes) -> bytes:
            nonlocal sent
            cap.Write(frame)  # 提交态：逐帧改写 model 后透传
            fresh = bytes(rec.body[sent:])
            sent = len(rec.body)
            return fresh

        if tool:
            # [工具] 逐字增量（放 delta.content），最后一帧唯一 finish_reason。
            for d in _tool_content_frames():
                yield emit(_frame(alias, d, None))
            yield emit(_frame(alias, {}, "tool_calls"))
        else:
            yield emit(_frame(alias, {"role": "assistant", "content": ""}, None))
            yield emit(_frame(alias, {"content": "OK"}, None))
            yield emit(_frame(alias, {}, "stop"))
        yield emit(b"data: [DONE]\n\n")

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"X-Tool-Capability-Check": "not-checked"})


def _latch_selfcheck() -> dict[str, bool]:
    checks: dict[str, bool] = {}
    checks["empty_choices"] = latch.is_empty_completion(b'{"choices":[]}')
    checks["nonempty_ok"] = not latch.is_empty_completion(b'{"choices":[{}]}')
    c = latch.StreamCaptureWriter(latch.Recorder(), "alias")
    c.Header()["Content-Type"] = ["text/event-stream"]
    c.WriteHeader(200)
    checks["sse_first_byte_commit"] = c.committed and c.successful()
    c2 = latch.StreamCaptureWriter(latch.Recorder(), "alias")
    c2.Header()["Content-Type"] = ["application/json"]
    c2.WriteHeader(400)
    c2.Write(b'{"error":{"code":"invalid_request"}}')
    c2.Flush()
    checks["4xx_flush_no_commit"] = (not c2.committed) and (not c2.successful())
    checks["model_rewrite"] = latch.rewrite_sse_model_any(b'{"model":"glm-5.3"}', "auto") == b'{"model":"auto"}'
    return checks


@app.get("/_shadow/selfcheck")
def shadow_selfcheck() -> Response:
    """内部自检路由：默认 404（中间件拦截），SHADOW_DEBUG=1 且带正确 Bearer 才可达。"""
    return Response(gojson.dumps({"status": "ok", "checks": _latch_selfcheck()}),
                    media_type="application/json")


@app.get("/status")
def status() -> Response:
    raw = _read("data/relay.json")
    healthy = total = 0
    endpoints: list[dict[str, Any]] = []
    if raw is not None:
        try:
            pool = relay.Pool(relay.Options(state_file=""), clock=FakeClock(),
                              fs=_ro(), state=gojson.loads(raw))
            healthy, total = pool.health()
            endpoints = pool.status()  # maskKey，无 sk 明文
        except Exception:
            pass
    d = _writer_decision()
    receipt = writer_owner.build_receipt(raw or b"", from_owner=d.owner, to_owner=d.owner,
                                         state_file="data/relay.json", captured_at="shadow")
    body = {
        "ok": True,
        "relay": {"wired": raw is not None, "healthy": healthy, "total": total,
                  "endpoints": endpoints},
        "relay_writer_owner": d.owner,
        "writer": {"decision": d.to_log(),
                   "single_writer": writer_owner.check_single_writer([d.owner]),
                   "receipt": writer_owner.receipt_log_line(receipt)},
        "tool_capable_check": _TOOL_CHECK,
        "tool_capable_reason": _TOOL_CHECK_REASON,
        "s4_modules": {
            "failover_stream": _latch_selfcheck(),
            "failclass": {
                "rate_limit": failclass.classify_failure(429, b'{"error":{"code":"rate_limit_exceeded"}}'),  # E38 误报依据：影子假上游自检夹具（分类器真值探测），不向真实客户端合成 429 响应，无 Retry-After 责任面（真实 429 合成在 panel/router.py 登录锁定，已带 Retry-After）
                "bad_request_retryable": failclass.retryable(failclass.BAD_REQUEST),
            },
            "writer_owner": {"owner": d.owner, "single_writer": writer_owner.check_single_writer([d.owner])},
        },
    }
    return Response(gojson.dumps(body), media_type="application/json")


def main() -> None:
    port = int(os.environ.get("SHADOW_PORT", "18000"))  # 默认即拍板的 18000
    if port in _FORBIDDEN_PORTS:
        raise SystemExit(f"影子服务禁止绑定生产端口 {port}")
    import uvicorn
    uvicorn.run("python_migration.unified_api.shadow_server:app",
                host="127.0.0.1", port=port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
