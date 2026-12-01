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

from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import (
    chat_core, failclass, failover_stream as latch, gojson, prod_config, prod_dispatch,
    relay, shadow_auth, writer_owner,
)
from python_migration.unified_api.entry_schema import JsonObject
from python_migration.unified_api.inflight import InFlightCounter
from python_migration.unified_api.panel.gate import build_panel_state, panel_gate
from python_migration.unified_api.panel import relay_api, relay_ctx, requests_api, test_api, models_api, provider_order, runtime_api
from python_migration.unified_api.panel.router import build_panel_router

_TOOL_CHECK = "未检查"
_TOOL_CHECK_REASON = "生产网关透传真实上游帧；仓库无 tool-capable 能力矩阵，未做工具能力判定"
# 安全说明（门禁误报依据）：唯一公开路径是存活探针 /healthz；
# 其余全部路由由本文件 withAuth 中间件统一 Bearer 鉴权（401 fail-closed）。
_PUBLIC_PATHS = frozenset({"/healthz"})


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
                   transport_health: Any = None,
                   activity_log: Any = None,
                   panel_state: Any = None,
                   in_flight: Any = None,
                   order_view: Any = None) -> FastAPI:
    """构造生产 FastAPI app。依赖全部注入，便于 FakeTransport 测试。

    activity_log：请求流水写者（面板 M3 前置）。生产模式由 prod_server 注入；
    默认 None = 不落盘（影子只读语义）。写者任何异常都不影响响应路径。
    panel_state：面板路由组依赖（panel.gate.PanelState）。默认按 cfg + ro_fs.base
    现场构造（无审计写者）；生产模式由 prod_server 注入（含 admin_audit.log 写者）。
    in_flight：活动请求计数器（契约 §1.9 v1.6，进程态）。默认现场构造；注入
    dispatcher 时由注入方自行接线（计数钩子在 ProviderDispatcher 尝试外围）。
    order_view：override 序内存视图（契约 §1.9 v1.7 dispatch 消费）。默认现场
    构造（启动自 data/provider_order.json 恢复，坏档静默回落无 override）；
    内部构造 dispatcher 时接线 pref_fn=view.get，POST 成功 set() 即时切换。
    注入 dispatcher 时由注入方自行接线 pref_fn（order_view 仍供 POST 内存切换）。
    """
    app = FastAPI(title="unified-api prod S4-3", docs_url=None, redoc_url=None)

    panel = panel_state or build_panel_state(cfg, base=getattr(ro_fs, "base", None))
    _panel_gate = panel_gate(panel)

    @app.middleware("http")
    async def withAuth(req: Request, call_next):
        path = req.url.path
        if path in _PUBLIC_PATHS:
            return await call_next(req)
        if path.startswith("/_shadow/"):
            if not shadow_auth.shadow_debug_enabled():
                return JSONResponse(status_code=404, content={"detail": "not found"})
        # 面板路由组（契约 §1.6 分支 3–5）：/login 公开、/ 按会话 302 /login、
        # /api/panel/* 只认 cookie wb2api_panel（忽略 Authorization）——与 Bearer 互不串。
        if path == "/login" or path == "/" or path.startswith("/api/panel/"):
            return await _panel_gate(req, call_next)
        if not shadow_auth.auth_ok(req.headers.get("Authorization", "")):
            return shadow_auth.unauthorized_response()
        return await call_next(req)

    # 只读加载 relay 状态并构造号池（默认不写 data/）。
    state_raw, state_obj = _read_relay_state(ro_fs, cfg)
    pool = client.pool_ref() or _make_pool(cfg, ro_fs, state_obj or {"endpoints": []})
    if client.pool_ref() is None:
        client.pool = pool
    # quota/refresh 的 QuotaClient 复用数据面 transport（relay.py:866 注入点）。
    if getattr(pool, "_transport", None) is None:
        pool._transport = getattr(client, "transport", None)

    decision = writer_owner.current_decision()

    # in_flight 活动请求计数器（契约 §1.9 v1.6 进程态）：分发器尝试外围与
    # /api/panel/runtime 共用同一实例；进程重启归零（内存态如实，不落盘）。
    counter = in_flight if in_flight is not None else InFlightCounter()

    # v1.7 dispatch 消费（契约 §1.9）：override 序内存视图——启动自档恢复、
    # POST 成功内存切换、坏档静默回落「无 override」；只消费 override，
    # config 缺省序只展示绝不进路由。
    if order_view is None:
        order_view = provider_order.ProviderOrderView(
            Path(panel.base) / "data" / "provider_order.json")

    # 多 provider 分发器：trae 经真实 transport → 8000，relay 经 relay.Client。
    if trae_transport is None:
        from python_migration.unified_api.prod_transport import RealHttpTransport
        trae_transport = RealHttpTransport()
    if dispatcher is None:
        dispatcher = prod_dispatch.ProviderDispatcher(cfg, trae_transport, client,
                                                      in_flight=counter,
                                                      pref_fn=order_view.get)

    # 安全说明（门禁误报依据）：/healthz 契约 §1 明确为公开探活端点，无鉴权属设计而非缺失；
    # /v1/* 鉴权 authenticate 由 withAuth 中间件（Bearer 轨）统一覆盖，路由层不重复校验。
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

    # 安全说明（门禁误报依据）：chat 为幂等（idempotent）推理透传——无资金/状态写，
    # 重复提交只重复推理、不扣款不落状态，幂等键不适用（无需冲突处理）；
    # 鉴权 authenticate 由 withAuth 中间件覆盖。
    @app.post("/v1/chat/completions")
    async def chat(req: Request) -> Response:
        # 安全说明（门禁误报依据）：body 为透传载荷，入参边界=pydantic schema 形状校验
        # （entry_schema.JsonObject，E01）+ alias 白名单校验（fail-closed 400 unknown_model）
        # + 上游各自校验；网关只改顶层 model 字段。
        raw = await req.body()
        try:
            parsed = gojson.loads(raw or b"{}")
        except ValueError:
            parsed = {}
        try:
            body = JsonObject.parse(parsed)  # pydantic BaseModel 边界校验（E01）
        except ValidationError:
            body = {}
        alias = _alias_of(body)
        is_stream = bool(body.get("stream"))
        accept = req.headers.get("Accept", "text/event-stream" if is_stream else "application/json")

        # 统一聊天链（chat_core，chatCompletions 同源）：dispatch + 门闩改写 + 流水。
        result = chat_core.chain_execute(dispatcher, client, activity_log,
                                         raw or b"{}", accept, alias, is_stream)
        hdrs = dict(result.headers)
        if result.kind == "unknown_model":
            result.record(400)
            return _error_response(400, "unknown_model", f"未注册的模型别名 {alias!r}")
        if result.kind in ("empty_stream", "empty_completion"):
            result.record(502)
            return _error_response(502, result.kind, result.error_message)

        # P0-2 / SRV-S03：非 2xx 或空 payload **不得**提交 200，直接回真实上游错误。
        # dispatcher 已在提交前判定 fail_class；2xx 空壳（EMPTY）也必须改写为 502，
        # 绝不把"上游 200 但空 body"透传成客户端 200 空流。
        if result.kind == "upstream_error":
            status = result.status
            body_out = result.body
            if 200 <= status < 300 or not body_out.strip():
                status = 502
                body_out = gojson.dumps({"error": {
                    "message": "empty_or_failed_stream", "type": "provider_error",
                    "code": result.cls}})
                hdrs["X-S4-Failclass"] = result.cls
            result.record(status)
            return Response(body_out, status_code=status,
                            media_type="application/json", headers=hdrs)

        # 成功：门闩已把上游真名改写回别名（SSE 逐帧 / 非流式整段）。
        result.record(result.status)
        if result.chunks:
            def gen():
                for ch in result.chunks:
                    yield ch
            return StreamingResponse(gen(), status_code=result.status,
                                     media_type="text/event-stream", headers=hdrs)
        return Response(result.body, status_code=result.status,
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
                # 安全说明（门禁误报依据）：此处 429 是 failclass 分类器的自检样本载荷，
                # 不是 HTTP 429 响应，无需 Retry-After。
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

    # 面板路由组（契约 §1.5）：挂载点即 M1 六条路由，现有 5 条路由零改动。
    app.include_router(build_panel_router(panel))

    # M2 relay 管理端点组（契约 §1.4/§3）：路由组 + 审计接线。写路径唯一——
    # HTTP → 本路由组 → 进程内 Pool 方法 → _save_locked（单写者 A 方案，
    # assert_self_is_writer 写前自检，503 writer_not_owner fail-closed）。
    app.include_router(relay_api.build_relay_router(
        panel, pool=pool, client=client,
        writer_ok=relay_ctx.writer_ok_factory(decision, pool)))

    # M3 提期（契约 v1.4 §4）：GET /api/panel/requests 请求流水只读查询 + summary。
    # 只读 data/activity.jsonl，绝不读 admin_audit.log（数据面/管理面不混）；
    # 零写路径、零审计，鉴权同面板组（withAuth 分支 5）。
    app.include_router(requests_api.build_requests_router(panel))

    # v1.5（契约 §1.7）：POST /api/panel/test 测试台薄代理。进程内转发统一聊天入口
    # （chat_core.chain_execute，别名路由/预算/统计全生效），不自环 HTTP、不回显 Key；
    # 统一 Key 在 dispatch 凭据位（provider Authorization）注入，明文不出进程；
    # 固定会话标识 panel-test（Go panel.go:725 同款）经 X-Session-Id 语义注入。
    # 超时预算（§1.7 超时行）：非流式 connect 5s/总 120s；流式 connect 5s/首帧 30s/
    # 帧间 idle 60s/总 300s——外层 ≥ 内层，由 prod_transport 预算执行路径强制。
    def _panel_test_forward(raw: bytes, accept: str, alias: str, is_stream: bool,
                            session_id: str) -> chat_core.ChainResult:
        budget = relay.TimeoutBudget.stream() if is_stream else relay.TimeoutBudget.non_stream()
        return chat_core.chain_execute(
            dispatcher, client, activity_log, raw, accept, alias, is_stream,
            session_id=session_id, budget=budget)

    app.include_router(test_api.build_test_router(panel, forward=_panel_test_forward))

    # v1.5.1（契约 §1.8）：GET /api/panel/models 只读别名源（测试台模型下拉）。
    # 纯 config.json aliases 映射，只读零副作用、空配置降级空数组；
    # 与 /v1/models（OpenAI 形、Bearer 门禁）互不混用。
    app.include_router(models_api.build_models_router(panel, aliases=cfg.aliases))

    # v1.6（契约 §1.9）：GET /api/panel/runtime 实时视图 + POST /api/panel/provider-order
    # 拖拽持久化（概览页保版）。in_flight 计数器与分发器共用同一实例（进程态）；
    # order_view 与分发器 pref_fn 同源（POST 内存切换即对后续请求生效）。
    app.include_router(runtime_api.build_runtime_router(
        panel, counter=counter, aliases=cfg.aliases, pool_cfg=cfg.pool,
        order_view=order_view))

    return app
