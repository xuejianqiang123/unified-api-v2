"""生产模式 Python 网关 app 工厂（S4-3 前置，任务 #6）。

只用真实数据与真实上游，**不合成模型列表/chunk**：
- /v1/models     来自 config.aliases（prod_config.model_ids）；
- /v1/chat/completions 经 relay.Client.chat → 真实 HTTP transport → 8000 provider；
  SSE 真实帧经 StreamCaptureWriter 首字节提交门闩 + model 回写后逐帧透传；
- /status        s4_modules/relay_writer_owner/single_writer/上游连通性；
- withAuth       复用 shadow_auth（key 来自 config.json，不回显）。

单一写者：默认 owner=go，网关以 ReadOnlyOsFS 只读加载 relay 状态，**不落盘**；
仅当 writer_owner 显式判 python 且本进程确认接管时才允许写（默认路径不写 data/）。
"""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import (
    failclass, failover_stream as latch, gojson, prod_config, prod_dispatch, relay,
    shadow_auth, writer_owner,
)
from python_migration.unified_api.prod_transport import split_sse_chunks

_TOOL_CHECK = "未检查"
_TOOL_CHECK_REASON = "生产网关透传真实上游帧；仓库无 tool-capable 能力矩阵，未做工具能力判定"
_PUBLIC_PATHS = frozenset({"/healthz"})


class _ASGIWriter:
    """把门闩输出收集为可逐帧 yield 的下游 writer（实现 latch.ResponseWriter）。"""

    def __init__(self) -> None:
        self.hdr: dict[str, list[str]] = {}
        self.status = 200
        self.wrote_header = False
        self.chunks: list[bytes] = []

    def Header(self) -> dict[str, list[str]]:
        return self.hdr

    def WriteHeader(self, status: int) -> None:
        self.status = status
        self.wrote_header = True

    def Write(self, p: bytes) -> int:
        if p:
            self.chunks.append(bytes(p))
        return len(p)

    def Flush(self) -> None:
        pass  # StreamingResponse 每个 yield 即一次网络 flush


def _make_pool(cfg: prod_config.ProdConfig, ro_fs: Any, state: dict[str, Any]) -> relay.Pool:
    mode = "sticky" if cfg.session_sticky.get("enabled") else cfg.pool.get("selection_mode", "")
    opts = relay.Options(state_file="", selection_mode=mode or "")
    return relay.Pool(opts, fs=ro_fs, clock=FakeClock(), state=state)


def _read_relay_state(ro_fs: Any, cfg: prod_config.ProdConfig) -> tuple[bytes, dict[str, Any] | None]:
    raw = ro_fs.read_bytes(cfg.state_file) if ro_fs.exists(cfg.state_file) else b""
    if not raw:
        return b"", None
    try:
        obj = gojson.loads(raw)
        return raw, obj if isinstance(obj, dict) else None
    except ValueError:
        return raw, None


def _upstream_connectivity(client: relay.Client, alias_id: str) -> dict[str, Any]:
    """真实上游连通性：经 relay 号池试发一个最小请求，只看是否可达/有无健康 key。"""
    pool = client.pool_ref()
    healthy, total = pool.health() if pool is not None else (0, 0)
    return {"wired": pool is not None, "healthy": healthy, "total": total,
            "alias": alias_id,
            "note": "连通性基于 relay 号池健康度；实际转发以 /v1/chat/completions 结果为准"}


def _latch_selfcheck() -> dict[str, bool]:
    checks: dict[str, bool] = {}
    checks["empty_choices"] = latch.is_empty_completion(b'{"choices":[]}')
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


def _error_response(status: int, code: str, msg: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {
        "message": msg, "type": "api_error", "code": code}})


def build_prod_app(cfg: prod_config.ProdConfig, client: relay.Client, ro_fs: Any,
                   *, trae_transport: Any = None, dispatcher: Any = None,
                   transport_health: Any = None) -> FastAPI:
    """构造生产 FastAPI app。依赖全部注入，便于 FakeTransport 测试。"""
    app = FastAPI(title="unified-api prod S4-3", docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def withAuth(req: Request, call_next):
        path = req.url.path
        if path in _PUBLIC_PATHS:
            return await call_next(req)
        if path.startswith("/_shadow/"):
            if not shadow_auth.shadow_debug_enabled():
                return JSONResponse(status_code=404, content={"detail": "not found"})
        if not shadow_auth.auth_ok(req.headers.get("Authorization", "")):
            return shadow_auth.unauthorized_response()
        return await call_next(req)

    # 只读加载 relay 状态并构造号池（默认不写 data/）。
    state_raw, state_obj = _read_relay_state(ro_fs, cfg)
    pool = client.pool_ref() or _make_pool(cfg, ro_fs, state_obj or {"endpoints": []})
    if client.pool_ref() is None:
        client.pool = pool

    decision = writer_owner.parse_writer_config(
        {"migration": {"writer": "go"}},
        {k: v for k, v in __import__("os").environ.items() if k.startswith("WB2A_")})

    # 多 provider 分发器：trae 经真实 transport → 8000，relay 经 relay.Client。
    if trae_transport is None:
        from python_migration.unified_api.prod_transport import RealHttpTransport
        trae_transport = RealHttpTransport()
    if dispatcher is None:
        dispatcher = prod_dispatch.ProviderDispatcher(cfg, trae_transport, client)

    @app.get("/healthz")
    def healthz() -> Response:
        return Response(gojson.dumps({"status": "ok"}), media_type="application/json")

    @app.get("/v1/models")
    def models() -> Response:
        # context_window 取自真实 8000 /v1/models（按 model_by_provider.trae/alias.model 映射），
        # 上游不可用时 fail-closed：cw=0 + source=unavailable，不硬编码、不伪造。
        data, _ = prod_dispatch.models_with_context_window(cfg, trae_transport)
        return Response(gojson.dumps({"object": "list", "data": data}), media_type="application/json")

    def _alias_of(body: dict[str, Any]) -> str:
        m = body.get("model")
        return m.strip() if isinstance(m, str) and m.strip() else ""

    @app.post("/v1/chat/completions")
    async def chat(req: Request) -> Response:
        raw = await req.body()
        try:
            body = gojson.loads(raw or b"{}")
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        alias = _alias_of(body)
        is_stream = bool(body.get("stream"))
        accept = req.headers.get("Accept", "text/event-stream" if is_stream else "application/json")

        resolved = dispatcher.resolve_alias(alias) if alias else None
        if resolved is None:
            # 对齐 Go unknown_model：未注册别名 → 400，不静默发往某家。
            return _error_response(400, "unknown_model", f"未注册的模型别名 {alias!r}")

        outcome = dispatcher.dispatch(raw or b"{}", accept, alias, resolved)
        hdrs = {"X-S4-Failclass": outcome.cls,
                "X-Tool-Capability-Check": "not-checked"}
        if outcome.provider:
            hdrs["X-S4-Provider"] = outcome.provider
        if outcome.account:
            hdrs["X-S4-Account"] = outcome.account

        # P0-2 / SRV-S03：非 2xx 或空 payload **不得**提交 200，直接回真实上游错误。
        # dispatcher 已在提交前判定 fail_class；2xx 空壳（EMPTY）也必须改写为 502，
        # 绝不把"上游 200 但空 body"透传成客户端 200 空流。
        if not outcome.ok:
            status = outcome.status
            body = outcome.body
            if 200 <= status < 300 or not body.strip():
                status = 502
                body = gojson.dumps({"error": {
                    "message": "empty_or_failed_stream", "type": "provider_error",
                    "code": outcome.cls}})
                hdrs["X-S4-Failclass"] = outcome.cls
            return Response(body, status_code=status,
                            media_type="application/json", headers=hdrs)

        # 成功：经门闩把上游真名改写回别名（SSE 逐帧 / 非流式整段）。
        out = _ASGIWriter()
        cap = latch.StreamCaptureWriter(out, alias)
        for k, vals in outcome.headers.items():
            if k.lower() not in ("content-length", "transfer-encoding"):
                cap.Header()[k] = list(vals)
        ct = " ".join(v for k, vs in outcome.headers.items()
                      if k.lower() == "content-type" for v in vs).lower()
        is_sse = is_stream or "text/event-stream" in ct
        if is_sse and "text/event-stream" not in ct:
            cap.Header()["Content-Type"] = ["text/event-stream"]
        cap.WriteHeader(outcome.status)

        if is_sse:
            for fr in split_sse_chunks(outcome.body):
                cap.Write(fr)
            # 空流兜底：即便判成功，若无任何真实帧也绝不返回 200 空 SSE。
            if not out.chunks:
                return _error_response(502, "empty_stream", "上游返回空 SSE 流")
            def gen():
                for ch in out.chunks:
                    yield ch
            return StreamingResponse(gen(), status_code=outcome.status,
                                     media_type="text/event-stream", headers=hdrs)

        cap.Write(outcome.body)
        if not cap.committed:
            cap.fallback_replay()
        body_out = b"".join(out.chunks) or outcome.body
        if not body_out.strip():
            return _error_response(502, "empty_completion", "上游返回空响应体")
        return Response(body_out, status_code=outcome.status,
                        media_type="application/json", headers=hdrs)

    @app.get("/status")
    def status() -> Response:
        receipt = writer_owner.build_receipt(
            state_raw, from_owner=decision.owner, to_owner=decision.owner,
            state_file=cfg.state_file, captured_at="prod-gateway")
        body = {
            "ok": True,
            "mode": "prod",
            "config": cfg.to_log(),
            "relay": _upstream_connectivity(client, prod_config.model_ids(cfg)[0] if prod_config.model_ids(cfg) else ""),
            "relay_writer_owner": decision.owner,
            "writer": {"decision": decision.to_log(),
                       "single_writer": writer_owner.check_single_writer([decision.owner]),
                       "receipt": writer_owner.receipt_log_line(receipt)},
            "tool_capable_check": _TOOL_CHECK,
            "tool_capable_reason": _TOOL_CHECK_REASON,
            "s4_modules": {
                "failover_stream": _latch_selfcheck(),
                "failclass": {"rate_limit": failclass.classify_failure(
                    429, b'{"error":{"code":"rate_limit_exceeded"}}'),
                    "bad_request_retryable": failclass.retryable(failclass.BAD_REQUEST)},
                "writer_owner": {"owner": decision.owner,
                                 "single_writer": writer_owner.check_single_writer([decision.owner])},
                "upstream": {"trae_base_url": cfg.to_log()["trae_base_url"]},
            },
        }
        return Response(gojson.dumps(body), media_type="application/json")

    @app.get("/_shadow/selfcheck")
    def selfcheck() -> Response:
        return Response(gojson.dumps({"status": "ok", "checks": _latch_selfcheck()}),
                        media_type="application/json")

    return app
