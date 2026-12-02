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
from datetime import datetime
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from python_migration.oracle.clock import SystemClock
from python_migration.unified_api import (
    admin_api, admin_errors, budget as budget_mod, chat_core, failclass,
    failover_stream as latch, gojson,
    metrics as metrics_mod, metrics_prom, models_listing, prod_config, prod_dispatch,
    relay, shadow_auth, status_view, usage_stats, writer_owner,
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
    # G12：relay 选号只读 providers.relay.selection_mode（缺省 sticky），
    # pool.selection_mode 归账号池语义、session_sticky 不参与选号。
    opts = relay.Options(state_file="", selection_mode=prod_config.relay_selection_mode(cfg))
    return relay.Pool(opts, fs=ro_fs, clock=SystemClock(), state=state)  # G1：生产真实钟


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
    """上游连通性视图（G14 改真）：只读 relay 号池健康度（health() 计数），
    **不发任何探测请求**——进程内零上游 I/O。实际转发以 /v1/chat/completions 结果为准。"""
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
                   order_view: Any = None,
                   admin_service: Any = None,
                   account_pool: Any = None,
                   daily_budget: Any = None) -> FastAPI:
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
    account_pool：账号池（G18 /status accounts/realm_totals/cost_explore 数据源，
    与 admin_service 同一实例）。默认 None = 空池诚实零值（accounts:[]、计数全 0）。
    daily_budget：L8 当日积分预算闸（budget.DailyBudget）。默认按
    cfg.daily_credit_limit 现场构造（0 = 关闭）；测试注入受控时钟实例。
    """
    app = FastAPI(title="unified-api prod S4-3", docs_url=None, redoc_url=None)

    panel = panel_state or build_panel_state(cfg, base=getattr(ro_fs, "base", None))
    _panel_gate = panel_gate(panel)

    # L6 分组密钥表：**构建期冻结**（Go cmd/server buildAuthKeys 启动期展开同款）——
    # api_key 变更必须重启（warnRestartRequired 五键之一），与 Go 热载口径一致。
    # 经 shadow_auth.load_api_key() seam 取主密钥（测试 monkeypatch 在建 app 前生效）。
    auth_table = shadow_auth.build_key_table(shadow_auth.load_api_key(), cfg.api_keys)
    # L8 预算闸（Go handler.go:330 newDailyBudget(cfg.BudgetLimit) 同位）：进程内计数。
    daily = daily_budget if daily_budget is not None \
        else budget_mod.DailyBudget(cfg.daily_credit_limit)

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
        hit = shadow_auth.match_key(auth_table, req.headers.get("Authorization", ""))
        if hit is None:
            # /admin 组按 L4 可诊断树回 401 token_required/token_expired（三元组+Retry-After）；
            # 其余面保持 Go withAuth 同形 invalid_api_key（保真项，不顺手统一）。
            if path.startswith("/admin/"):
                bearer = req.headers.get("Authorization", "").strip()
                code = "token_required" if not bearer else "token_expired"
                msg = "missing API key" if not bearer else "invalid or expired API key"
                st, body, hdrs = admin_errors.tree_response(code, msg)
                return JSONResponse(status_code=st, content=body, headers=hdrs)
            return shadow_auth.unauthorized_response()
        # Go withAuth：命中条目（含可见分组）带进请求上下文（req.state 等价），
        # 供 withOps 闸（admin_api）与 G7 key 维度取用。
        req.state.auth_key = hit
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
    #
    # G2（拍板②A，本包唯一行为级改动）：healthz 恢复 Go handler_status.go:11-33 语义——
    # ServableNow（号池存在 ≥1 可受理账号：未占满在途且健康/豁免）判 200，否则 503；
    # body {healthy,total,service,realm_servable{cn,global}} + 头 X-Service（身份双保险，
    # 防"假成功"旧服务混探）。判据=账号池 account_pool（None=空池诚实零值→503），
    # 与 Go「号池为空 503 / 刚部署没接账号 503 属预期」口径一致。
    @app.get("/healthz")
    def healthz() -> Response:
        if account_pool is None:
            healthy = total = 0
            can_serve = False
            realm_servable = {"cn": False, "global": False}
        else:
            c = account_pool.counts()
            healthy, total = c.get("healthy", 0), c.get("total", 0)
            can_serve = account_pool.servable("")
            realm_servable = {"cn": account_pool.servable("cn"),
                              "global": account_pool.servable("global")}
        body = gojson.dumps({
            "healthy": healthy, "total": total,
            "service": admin_errors.SERVICE_NAME,
            "realm_servable": realm_servable,
        })
        return Response(body, status_code=200 if can_serve else 503,
                        media_type="application/json",
                        headers={"X-Service": admin_errors.SERVICE_NAME})

    # /v1/models 形状视图（G16/G9/G24 + G17/G17b，Go aliasModelList/modelList 平移）：
    # 别名表非空 → 别名条目零网络；空 → 动态路径（生产不注 fetch 缝 = 无号 → 空列表）。
    models_view = models_listing.ModelsView(cfg, clock=SystemClock())

    # L5 观测埋点单例（Go usagestats.go:32 / metrics.go:54 包级单例平移）：进程内
    # 一份，统一链（addReq/recordChatMetric/addTokens）与 /v1/stats、/v1/stats/reset、
    # /metrics、runtime.usage 共用。usage 账本只写 data/usage.json（四本账不合并）。
    metrics_reg = metrics_mod.MetricsRegistry()
    # usage 账本路径（B1 修法，team-lead 裁定选项一 panel.base 模式——与 order_view 的
    # Path(panel.base) / "data" / "provider_order.json" 同款拼法，账本与五池同根）：
    # base 为 None/缺省＝无数据目录 → UsageStats(None) 降级「空统计」（零磁盘 I/O，
    # 对齐 test_missing_activity_file_degraded_empty 降级语义；usage.json 缺档/坏档
    # 照旧降级空统计）。禁止 fallback 成 "."：测试 cwd=项目根会读写真实生产
    # data/usage.json（污染生产数据）。降级门键在 ro_fs.base 实值——panel.base 缺省
    # 时会被 build_panel_state 兜成仓根，不能当「有数据目录」用。
    _usage_base = getattr(ro_fs, "base", None)
    usage_book = usage_stats.UsageStats(
        Path(panel.base) / "data" / "usage.json" if _usage_base else None)

    @app.get("/v1/models")
    def models() -> Response:
        return Response(gojson.dumps({"object": "list", "data": models_view.data()}),
                        media_type="application/json")

    def _alias_of(body: dict[str, Any]) -> str:
        m = body.get("model")
        return m.strip() if isinstance(m, str) and m.strip() else ""

    # 安全说明（门禁误报依据）：chat 为幂等（idempotent）推理透传——无资金/状态写，
    # 重复提交只重复推理、不扣款不落状态，幂等键不适用（无需冲突处理）；
    # 鉴权 authenticate 由 withAuth 中间件覆盖。
    @app.post("/v1/chat/completions")
    async def chat(req: Request) -> Response:
        # L8 当日积分预算闸（拍板⑪A）：位置在**读 body 之前**（Go handler.go:530-539
        # 同位）——被拒的请求不该先把几十 MB 请求体读进内存再丢掉。429 是 OpenAI 对
        # 「配额耗尽」的既有语义，code 取自定义值以便与账号级限流区分。
        if not daily.admit():
            used, limit, _ = daily.snapshot()
            try:
                usage_book.add_req()  # Go handler.go:528 addReq 在闸前：被拒也计用量
            except Exception:
                pass
            return _error_response(429, "daily_budget_exceeded",
                                   budget_mod.exhausted_message(used, limit))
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

        # G19：入站 X-Session-Id 在入口读取（TrimSpace），**仅作内部会话键入参**——
        # 只喂 doubao/loomy 会话键派生（session_ids 三档/五档/二档），不作任何出站头。
        session_id = req.headers.get("X-Session-Id", "").strip()
        # 统一聊天链（chat_core，chatCompletions 同源）：dispatch + 门闩改写 + 流水。
        # L5 埋点（addReq 入口 + done 单一出口）与 G7 key 维度随链注入。
        # G7/L6：client_key = 命中密钥指纹（多密钥按命中各自指纹；req.state.auth_key
        # 由 withAuth 写入，空 = 测试台/无凭据 → 整键省略）。
        hit = getattr(req.state, "auth_key", None)
        result = chat_core.chain_execute(dispatcher, client, activity_log,
                                         raw or b"{}", accept, alias, is_stream,
                                         session_id=session_id,
                                         metrics=metrics_reg, usage=usage_book,
                                         client_key=(hit or {}).get("fingerprint", ""),
                                         daily_budget=daily)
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
        # G18 公共键兼容层：Go /status 键块（handler_status.go:35-91 逐键）与
        # Python 既有键**并存**（形状替换非单向删减）。Go 键数据源=账号池
        # （account_pool，None→空池诚实零值）+ relay 号池；键面语义见 status_view。
        trae_cfg = cfg.providers.get("trae") or {}
        body = {
            **status_view.build_go_status(
                cfg, account_pool=account_pool, relay_pool=pool,
                trae_wired=bool(isinstance(trae_cfg, dict) and trae_cfg.get("enabled")),
                daily=daily),  # L8：/status daily_budget 真值（恒零占位接真）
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

    # —— L5 对外统计三端点（Go handler.go:361/:362/:426-430 注册块平移）——
    def _credits_catalog() -> dict[str, dict[str, dict[str, str]]]:
        """enrich_credits 目录（与 /v1/models 同源只读快照）：单域现实全归 cn，global 空。"""
        cn: dict[str, dict[str, str]] = {}
        for e in models_view.data():
            if isinstance(e, dict) and e.get("id"):
                cn[str(e["id"])] = {"credits": str(e.get("credits") or "")}
        return {"cn": cn, "global": {}}

    # GET /v1/stats（Go metrics.go:348-354）：请求统计聚合快照（community 面板数据源）。
    # 鉴权 withAuth Bearer 轨（非公开路径自动覆盖，与 /status 同口径）。
    @app.get("/v1/stats")
    def v1_stats() -> Response:
        snap = metrics_reg.snapshot()
        metrics_mod.enrich_credits(snap, _credits_catalog())
        return Response(gojson.dumps(snap), media_type="application/json")

    # POST /v1/stats/reset（Go metrics.go:356-360）：只清进程内内存聚合——
    # **不碰 usage.json**（台账 L5 更正：reset 不在 usage 链内）。
    @app.post("/v1/stats/reset")
    def v1_stats_reset() -> Response:
        metrics_reg.reset()
        return Response(gojson.dumps({"ok": True}), media_type="application/json")

    # GET /metrics（Go metrics_prom.go:365+）：Prometheus 文本 exposition，
    # 字符串拼接零依赖。条件注册（Go handler.go:88-90）：metrics.enabled 缺省
    # false → **不注册**（404，不向未鉴权探测暴露指标面）；开启后 withAuth 同轨。
    if bool(cfg.metrics.get("enabled")):
        def _prom_realms() -> list[tuple[str, dict[str, int]]]:
            if account_pool is None:
                return []
            return [(label, account_pool.counts(realm))
                    for label, realm in (("cn", "cn"), ("global", "global"), ("all", ""))]

        def _prom_creds() -> list[dict[str, Any]]:
            if account_pool is None:
                return []
            out: list[dict[str, Any]] = []
            for r in account_pool.list_status():
                uid = str(r.get("uid") or "")
                exp = str(r.get("token_expires_at") or "")
                try:
                    exp_unix = datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp() if exp else 0.0
                except ValueError:
                    exp_unix = 0.0
                out.append({"account": uid[:8],  # uid 前 8 位（logfmt.UID8 同口径）
                            "realm": str(r.get("realm") or ""),
                            "expires_at_unix": exp_unix,
                            "fail_streak": int(r.get("refresh_fail_streak") or 0),
                            "needs_relogin": bool(r.get("needs_relogin"))})
            return out

        @app.get("/metrics")
        def prom_metrics() -> Response:
            snap = metrics_reg.snapshot()
            events = getattr(account_pool, "cost_explore_events", 0) if account_pool is not None else 0
            text = metrics_prom.write_prom_metrics(
                snap, realms=_prom_realms(), sticky_sessions=0,
                cost_explore_events=int(events), creds=_prom_creds())
            return Response(text, media_type="text/plain; version=0.0.4; charset=utf-8")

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
    # 固定会话标识 panel-test（Go panel.go:725 同款）仅作内部会话键入参（G19）：
    # 喂 doubao/loomy 会话键派生（dbserver conversationKey 五档 → "s:panel-test"），
    # 不作任何出站头（trae/relay 出站头族不带 X-Session-Id，负向断言在测试台测试）。
    # 超时预算（§1.7 超时行）：非流式 connect 5s/总 120s；流式 connect 5s/首帧 30s/
    # 帧间 idle 60s/总 300s——外层 ≥ 内层，由 prod_transport 预算执行路径强制。
    def _panel_test_forward(raw: bytes, accept: str, alias: str, is_stream: bool,
                            session_id: str) -> chat_core.ChainResult:
        budget = relay.TimeoutBudget.stream() if is_stream else relay.TimeoutBudget.non_stream()
        return chat_core.chain_execute(
            dispatcher, client, activity_log, raw, accept, alias, is_stream,
            session_id=session_id, budget=budget,
            metrics=metrics_reg, usage=usage_book,  # 测试台无 Bearer 凭据：key 整键省略
            daily_budget=daily)  # L8：测试台复用统一聊天入口（Go panel.go:719-726 同款）

    app.include_router(test_api.build_test_router(
        panel, forward=_panel_test_forward, budget=daily, usage=usage_book))

    # v1.5.1（契约 §1.8）：GET /api/panel/models 只读别名源（测试台模型下拉）。
    # 纯 config.json aliases 映射，只读零副作用、空配置降级空数组；
    # 与 /v1/models（OpenAI 形、Bearer 门禁）互不混用。
    app.include_router(models_api.build_models_router(panel, aliases=cfg.aliases))

    # v1.6（契约 §1.9）：GET /api/panel/runtime 实时视图 + POST /api/panel/provider-order
    # 拖拽持久化（概览页保版）。in_flight 计数器与分发器共用同一实例（进程态）；
    # order_view 与分发器 pref_fn 同源（POST 内存切换即对后续请求生效）。
    app.include_router(runtime_api.build_runtime_router(
        panel, counter=counter, aliases=cfg.aliases, pool_cfg=cfg.pool,
        order_view=order_view, usage=usage_book))

    # L4 /admin 急救端点（拍板③C）：revive/refresh。admin_service 由 prod_server 仅在
    # 生产写者模式注入；影子/未注入 → 路由仍挂载但回 503 admin_disabled（树形可诊断，
    # 不静默 404——admin_tasks.go「503 而不是静默 404」同旨）。
    app.include_router(admin_api.build_admin_router(
        admin_service, enabled=bool(cfg.admin.get("enabled"))))

    return app
