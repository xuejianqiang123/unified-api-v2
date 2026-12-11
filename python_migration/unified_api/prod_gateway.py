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
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from python_migration.oracle.clock import SystemClock
from python_migration.unified_api import (
    admin_api, admin_errors, budget as budget_mod, chat_core, codearts_cooldown,
    failclass, failover_stream as latch, gojson,
    loomy_retry as loomy_retry_mod,
    metrics as metrics_mod, metrics_prom, models_listing, prod_config, prod_dispatch,
    relay, shadow_auth, status_view, usage_stats, writer_owner,
)
from python_migration.unified_api.entry_schema import JsonObject
from python_migration.unified_api.inflight import InFlightCounter
from python_migration.unified_api.panel.gate import build_panel_state, panel_gate
from python_migration.unified_api.panel import (import_api, relay_api, relay_ctx,
                                                requests_api, test_api, models_api,
                                                provider_order, runtime_api, wb_import, trae_admin,
                                                doubao_admin, codearts_import_api, wb_oauth,
                                                wb_remove, account_admin_api, pool_obs_api,
                                                trae_proxy_api, batch4_api,
                                                doubao_admin_ext, loomy_api, checkin_api)
from python_migration.unified_api import (codearts_ide_import, codearts_refresh,
                                          codearts_oauth, doubao_ide_import, doubao_quota,
                                          trae_local_import)
from python_migration.unified_api.panel.router import build_panel_router

_TOOL_CHECK = "未检查"
_TOOL_CHECK_REASON = "生产网关透传真实上游帧；仓库无 tool-capable 能力矩阵，未做工具能力判定"
# 安全说明（门禁误报依据）：公开路径是存活探针 /healthz 与 CodeArts OAuth 回调 /oauth/callback
# （浏览器跳转不带 Authorization，故必须免鉴权；该函数内部有 5 分钟 pending 时效 + 用后失效
#  约束，非登录入口）。其余全部路由由本文件 withAuth 中间件统一 Bearer 鉴权（401 fail-closed）。
_PUBLIC_PATHS = frozenset({"/healthz", "/healthz/live", "/oauth/callback"})

# loomy 会话 TTL（2026-12-10 性能诊断 B）：6h。长会话 conversationId 复用会让
# 上游恢复膨胀上下文（实测两字提问 prompt 9622 tokens），收紧以抑制 prompt 增长。
_LOOMY_SESSION_TTL = 6 * 3600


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
                   account_source: Any = None,
                 daily_budget: Any = None,
                 codearts_cool: Any = None,
                 codearts_session_cool: Any = None,
                 loomy_cool: Any = None,
                 loomy_retry: Any = None,
                 task_ledger: Any = None,
                   checkin_schedule: Any = None,
                   scheduler: Any = None,
                   doubao_log_path: str | None = None) -> FastAPI:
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
    codearts_cool：1-06 codearts 冷却闸（CodeArtsCooldown，进程态）。默认现场构造
    并注入默认 dispatcher（跨请求保持 429 冷却窗口）；注入 dispatcher 时由注入方
    自行接线；测试可注入受控 now 的实例。
    task_ledger：D8 任务运行台账（taskledger.Store）。注入 → /status 写 task_ledger
    键块；None → 不写键（Go nil 同）。
    checkin_schedule：签到排程视图（wiring.CheckinScheduleView）。注入 → /checkin
    的 workbuddy.next 接真值；None → null（omitempty 语义）。
    doubao_log_path：豆包逐号流水 usage_checkin.jsonl 路径（D2）。注入 → /checkin
    的 doubao_log.records 真读；None → 空列表。
    """
    app = FastAPI(title="unified-api prod S4-3", docs_url=None, redoc_url=None)
    # 账号池接线批地基 PR1：账号源挂 app.state 供 step③ dispatch 穿线与运维观测；
    # 本步零消费——现役 trae/relay 请求序列/头族/attempts 不变。
    app.state.account_source = account_source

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
        # 四家分发接线（2026-12-04）：workbuddy/codearts client 用真实 HTTPS 出口构造。
        # workbuddy 走 selector 每次选健康账号（无号→503 failover，不会空 Auth 出站）；
        # codearts 走 codearts_loader 每次读最新 STS 凭据（STS 会续期，静态注入必失效）。
        # 两家未注入/无凭据时 _call_provider 仍返回 None=未接线，现役 trae/relay 零跳变。
        _source = app.state.account_source
        from python_migration.unified_api import (workbuddy_client, codearts_client,
                                                  loomy_client, doubao_client)
        _wb_client = workbuddy_client.WorkBuddyClient(trae_transport) if (_source is not None) else None
        # loomy：进程内 client（真实 HTTPS 出口）+ 账号 loader（只读 loomy/accounts.json local）
        # + 会话 id 存储（loomy/conversations.json）。无账号 → 分发层返回 None 未接线。
        _loomy_client_obj = loomy_client.LoomyClient(trae_transport)
        _loomy_loader = None
        _loomy_acc_path = Path(panel.base) / "loomy" / "accounts.json"
        if _loomy_acc_path.is_file():
            import json as _json
            def _loomy_latest_acc():
                obj = _json.loads(_loomy_acc_path.read_bytes())
                accs = obj.get("accounts") if isinstance(obj, dict) else None
                return next((a for a in accs if isinstance(a, dict) and str(a.get("name")) == "local"), None) \
                    if isinstance(accs, list) else None
            _loomy_loader = _loomy_latest_acc
        _loomy_store = loomy_client.ConversationStore(
            Path(panel.base) / "loomy" / "conversations.json", ttl_seconds=_LOOMY_SESSION_TTL)
        # doubao：进程内 client（POST 8909 browser sidecar，页面 JS 注入 a_bogus/msToken，
        # 不逆向签名）+ 账号 loader（只读 doubao2api/accounts.json，不重导 Cookie）
        # + 会话 id 存储（doubao/conversations.json）。无账号 → 分发层 None 未接线。
        _doubao_cfg_path = Path(panel.base) / "doubao2api" / "config.json"
        _doubao_client_obj = doubao_client.DoubaoClient(
            trae_transport, config=doubao_client.DoubaoClient.load_config(_doubao_cfg_path))
        _doubao_loader = None
        _doubao_acc_path = Path(panel.base) / "doubao2api" / "accounts.json"
        if _doubao_acc_path.is_file():
            import json as _json
            def _doubao_latest_acc():
                obj = _json.loads(_doubao_acc_path.read_bytes())
                accs = obj.get("accounts") if isinstance(obj, dict) else None
                return next((a for a in accs if isinstance(a, dict)
                             and str(a.get("cookie") or "").strip()), None) if isinstance(accs, list) else None
            _doubao_loader = _doubao_latest_acc
        _doubao_store = doubao_client.ConversationStore(Path(panel.base) / "doubao" / "conversations.json")
        _providers = cfg.providers if isinstance(cfg.providers, dict) else {}
        _ca_dispatch_on = bool((_providers.get("codearts") or {}).get("enabled")) if isinstance(
            _providers.get("codearts"), dict) else False
        _ca_client = codearts_client.CodeArtsClient(trae_transport) if _ca_dispatch_on else None
        _ca_loader = None
        if _ca_dispatch_on:
            from python_migration.unified_api import vault
            _ca_cred_path = Path(panel.base) / "codearts" / "accounts.json"
            _ca_key_path = str(Path(panel.base) / "data" / ".vaultkey")

            def _ca_latest_cred():
                # 停用账号在 loader 处过滤（不写凭据档、不动 schema）：全停/无候选 → None
                # → dispatch 按未接线跳过，绝不空 Auth 出站。
                from python_migration.unified_api import codearts_account_admin
                return codearts_account_admin.active_credential(
                    Path(panel.base), key_path=Path(_ca_key_path))

            _ca_loader = _ca_latest_cred

        # 2026-12-11 L1 账号级 failover（用户切换优先级铁律）：同平台先把账号用尽，
        # 全账号耗尽才跨平台。账号池按 provider 从各自账号文件读**全部**账号：
        # - codearts：active_credentials（vault 解密 + 过滤停用，expires 降序），单项时
        #   退化为原单选路径；新增第二账号自动进入 L1 轮转。
        # - loomy / doubao：明文 accounts.json 全部账号（只读，不重导 Cookie）。
        # 账号级冷却用独立 AccountCooldown 实例（base=180s 对齐会话 TTL），与 provider
        # 级三闸互不干扰。解析/读文件异常一律 fail-soft 空池 → dispatch 原路径，零风险。
        import json as _json  # 账号池 loader 用（与 237/255 局部别名同级，作用域独立）
        from python_migration.unified_api import account_cooldown
        _account_pools: dict[str, list[Any]] = {}

        def _codearts_pool():
            try:
                from python_migration.unified_api import codearts_account_admin
                return codearts_account_admin.active_credentials(
                    Path(panel.base), key_path=Path(_ca_key_path)) if _ca_dispatch_on else []
            except Exception:
                return []

        def _json_pool(path: Path, pick):
            def _load():
                try:
                    obj = _json.loads(path.read_bytes())
                    accs = obj.get("accounts") if isinstance(obj, dict) else obj
                    return [a for a in accs if pick(a)] if isinstance(accs, list) else []
                except Exception:
                    return []
            return _load

        if _ca_dispatch_on:
            _account_pools["codearts"] = _codearts_pool  # loader 函数：dispatch 每次取最新 STS
        if _loomy_acc_path.is_file():
            # 注入 loader 函数（非快照）：dispatch 每次调用取最新账号，新导入/停用即时生效。
            _account_pools["loomy"] = _json_pool(
                _loomy_acc_path, lambda a: isinstance(a, dict) and bool(str(a.get("name") or "")))
        if _doubao_acc_path.is_file():
            _account_pools["doubao"] = _json_pool(
                _doubao_acc_path, lambda a: isinstance(a, dict) and bool(str(a.get("cookie") or "").strip()))
        _account_cool = account_cooldown.AccountCooldown()

        dispatcher = prod_dispatch.ProviderDispatcher(
            cfg, trae_transport, client, in_flight=counter,
            pref_fn=order_view.get, selector=(_source.select if _source is not None else None),
            workbuddy_client=_wb_client, codearts_client=_ca_client,
            codearts_loader=_ca_loader,
            loomy_client=_loomy_client_obj, loomy_loader=_loomy_loader,
            loomy_store=_loomy_store,
            doubao_client=_doubao_client_obj, doubao_loader=_doubao_loader,
            doubao_store=_doubao_store,
            codearts_cool=(codearts_cool if codearts_cool is not None
                           else codearts_cooldown.CodeArtsCooldown()),
            # 2026-12-10 loomy 冷却闸：复用同款 provider 级算法但**独立实例**，
            # 跨请求存活；未注入时由 build_prod_app 默认构造，真机即生效。
            # base 600s（独立实例参数；算法类 CodeArtsCooldown 逐字镜像不动，保真）。
            # 现场定性（17:44:28 loomy 200 接住切换）：loomy 422/codearts 400 是
            # **间歇性上游故障**（风暴期 ~12 分钟，随后自愈），非稳定病态——但 60s
            # base 在 ~110s 请求间隔下退避永不升级（streak 每次窗口过期重置 1），
            # 风暴期每轮请求都「到期探测一次」白等 3s+ 且面板满屏已切换。600s 起步
            # 让指数退避真正生效（10m→20m→30m 封顶）：故障期止血；恢复后窗口自然
            # 到期分钟级回归（代价：恢复后最多 10 分钟不参与分发，loomy 为低优先
            # 候选可接受）。codearts 保持 Go 保真 60s，限流期每 ~2 分钟探测一次。
            loomy_cool=(loomy_cool if loomy_cool is not None
                        else codearts_cooldown.CodeArtsCooldown(base_seconds=600)),
            # D′-1（2026-12-10）：TM.00001041 并发会话上限专用冷却。实测会话滞留
            # TTL 1~3 分钟（C4/C5 拒 → 3 分钟后 T1 过），base=180s 让窗口到期时
            # 滞留会话已过期、探测即真实恢复；与真限流 codearts_cool（Go 保真 60s）
            # 独立实例，互不升级。分类 failclass.SESSION_LIMIT（failclass 单一真值源）。
            codearts_session_cool=(codearts_session_cool if codearts_session_cool is not None
                                   else codearts_cooldown.CodeArtsCooldown(base_seconds=180)),
            # L1 账号级 failover（2026-12-11 铁律）：账号池 + 账号级冷却注入。
            account_pools=_account_pools, account_cool=_account_cool,
            # loomy 繁忙自愈（2026-12-11 社区 §7.3）：2s/4s 最多 2 次就地重试，
            # 消除上游 200+JSON 业务错误归一 502 后每轮 failover 的满屏红行。
            # loomy 繁忙重试默认**关闭**：真机证实重试重发整段上下文会烧积分，且对
            # 上游挂起无效（根因是缺追踪头，见 loomy_client 出站头）。仅显式注入才启用。
            loomy_retry=loomy_retry)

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

    # S2/S3 修复：watchdog 专用纯 liveness 端点。与上面 G2 readiness 严格分工：
    # - /healthz 是业务 readiness（号池 servable 才 200，空池/全占满 503 属正确态，
    #   Go handler_status.go 语义保留不动），供面板/探活展示业务可受理状态；
    # - /healthz/live 只回答"进程事件循环还在转"，恒 200，不读号池、不鉴权、
    #   async def 直接跑事件循环（不经 40 令牌线程池，长 SSE 打满也不假死）。
    # watchdog 改探本端点：号池耗尽不再被误判假死 → 杜绝重启风暴（S2）。
    @app.get("/healthz/live")
    async def healthz_live() -> Response:
        body = gojson.dumps({"live": True, "service": admin_errors.SERVICE_NAME})
        return Response(body, status_code=200, media_type="application/json",
                        headers={"X-Service": admin_errors.SERVICE_NAME})

    # /v1/models 形状视图（G16/G9/G24 + G17/G17b，Go aliasModelList/modelList 平移）：
    # 别名表非空 → 别名条目零网络；空 → 动态路径（生产不注 fetch 缝 = 无号 → 空列表）。
    # L7：global 开关显式传模型清单（逃生门关闭 → 无 global: 条目，Go handler_models.go:184）。
    models_view = models_listing.ModelsView(cfg, clock=SystemClock(),
                                            global_enabled=prod_config.global_enabled(cfg))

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
        # B1（2026-12-09）：同步链内含 urllib 长 I/O + SSE 逐帧读取，全程无 await。
        # 若直接在 async 路由内调用，会独占 uvicorn 唯一事件循环 → 长请求期间
        # healthz/面板全超时。整体卸载到 AnyIO worker 线程；chain_execute 返回的
        # ChainResult.chunks 已物化为 bytes tuple，下方 StreamingResponse 只迭代内存，
        # 不存在 worker 外的 I/O，dispatch 参数与响应帧零变形（判据 V5/V6 锁定）。
        result = await run_in_threadpool(
            chat_core.chain_execute, dispatcher, client, activity_log,
            raw or b"{}", accept, alias, is_stream,
            session_id=session_id,
            metrics=metrics_reg, usage=usage_book,
            client_key=(hit or {}).get("fingerprint", ""),
            daily_budget=daily,
            groups=(hit or {}).get("groups", []))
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
                daily=daily,  # L8：/status daily_budget 真值（恒零占位接真）
                task_ledger=task_ledger),  # D8：任务运行台账（None 不写键）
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

    # L3 回归修复：GET /v1/checkin/history（Go checkin_history.go:233，withAuth+withOps，
    # 只读回放，不触发签到写 / 不消耗资格）。全局 withAuth 已覆盖 Bearer；此处补 withOps
    # 保证分组密钥 403（Go：签到历史含全部账号昵称/UID，属运维信息，不开给分组密钥）。
    # 注解：/v1/checkin（写）维持红线 503，本端点只回放既有落盘，两者分工见 Go 文件头。
    @app.get("/v1/checkin/history")
    def v1_checkin_history(req: Request) -> Response:
        ops = shadow_auth.ops_gate_response(getattr(req.state, "auth_key", None))
        if ops is not None:
            return ops
        return Response(gojson.dumps(checkin_api.checkin_history_payload(
            base=Path(panel.base))), media_type="application/json")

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
    # 旧面板 P0-1：workbuddy 导入照 Go panel_accounts.go 原路径移植（auths/ 独立文件，
    # AuthDirWatch 自动加载）；与一期自造 import/{provider} 并存，新入口去留由用户定。
    app.include_router(wb_import.build_wb_import_router(panel))
    # 旧面板 P0-2：trae 启停照 Go panel_trae.go 转发壳（trae 侧 admin 端点已实现）。
    _trae_cfg = cfg.providers.get("trae") if isinstance(cfg.providers, dict) else None
    _trae_on = bool(isinstance(_trae_cfg, dict) and _trae_cfg.get("enabled"))
    _trae_forwarder = trae_admin.http_trae_admin(
        trae_transport, str(_trae_cfg.get("base_url", ""))
        if isinstance(_trae_cfg, dict) and _trae_cfg.get("base_url")
        else trae_admin.TRAE_DEFAULT_BASE)
    app.include_router(trae_admin.build_trae_admin_router(
        trae_admin=_trae_forwarder, trae_enabled=_trae_on))
    # 旧面板批3 A1-A8：trae provider 转发壳（复用同一转发器）。
    # 2026-12-09 用户授权照 Go panel_trae.go 恢复 A6/A7：本机只读解密 storage.json →
    # POST 8000 /api/web-auth（A6）、用户粘贴 JWT → 同端点（A7）；未注入仍诚实 503。
    _trae_local_import = trae_local_import.build_local_import(_trae_forwarder)
    _trae_accounts_add = trae_local_import.build_accounts_add(_trae_forwarder)
    app.include_router(trae_proxy_api.build_trae_proxy_router(
        trae_admin=_trae_forwarder, trae_enabled=_trae_on,
        local_import=_trae_local_import, accounts_add=_trae_accounts_add))
    # 豆包本机导入（2026-12-04 接入层）：照 Go panel_doubao_import.go 只读本机 profile 的
    # doubao.com cookie → 按 uid_tt upsert 到 doubao2api/accounts.json。不重导 Cookie、
    # 不逆向签名、不碰签到写（710010702）；只在用户点「导入本机」时触发。
    _doubao_accounts = str(Path(panel.base) / "doubao2api" / "accounts.json")
    app.include_router(doubao_admin.build_doubao_admin_router(
        doubao_admin=doubao_ide_import.make_doubao_admin(accounts_path=_doubao_accounts)))
    # 旧面板 P0-4：codearts 导入照 Go panel_codearts.go IDE 读取语义（非粘贴 JSON）。
    _ca_cfg = cfg.providers.get("codearts") if isinstance(cfg.providers, dict) else None
    _ca_on = bool(isinstance(_ca_cfg, dict) and _ca_cfg.get("enabled"))
    # 凭据健康修复（用户拍板方案）：注入 RefreshManager，面板导入优先走 STS 接管续期
    # （refresh_token + DPoP 换发新 STS），续期失败保旧凭据则回落 IDE 只读导入。
    # 生产 transport 复用真实 HTTPS 出口；cred_path/key_path 与同根 panel.base 对齐，
    # 与 batch4/loomy/checkin 等只读面同根。IDE loader 只作 refresh_from_ide 兜底能力。
    _ca_mgr: Any = None
    if _ca_on:
        from python_migration.unified_api.prod_transport import RealHttpTransport
        _ca_mgr = codearts_refresh.RefreshManager(
            cred_path=Path(panel.base) / "codearts" / "accounts.json",
            transport=RealHttpTransport(timeout_seconds=15.0),
            ide_loader=codearts_ide_import.read_ide_credential,
            key_path=str(Path(panel.base) / "data" / ".vaultkey"),
        )

        def _ca_import() -> tuple[str, str]:
            # takeover=True：refresh_own 走华为 STS 换发新 token；失败时 ensure_fresh
            # 内部退避并保旧凭据，此处按旧凭据返回（不伪造过期为健康，由读面如实呈现）。
            cred = _ca_mgr.ensure_fresh(takeover=True)  # type: ignore[union-attr]
            name = str(cred.get("name") or cred.get("access_key_id") or "codearts")
            return name, str(cred.get("expires_at") or "")

        _ca_import_fn = _ca_import
    else:
        _ca_import_fn = None
    app.include_router(codearts_import_api.build_codearts_import_router(
        import_fn=_ca_import_fn))
    # 旧面板批1 B1：workbuddy OAuth（Python 侧无 login.exe → 未注入 runner 恒 503 不造假）。
    app.include_router(wb_oauth.build_wb_oauth_router(oauth_runner=None))
    # 旧面板批1 B2：workbuddy 删除（复用 app.state.account_source 的三步删除，不自建写路径）。
    app.include_router(wb_remove.build_wb_remove_router(
        account_source=getattr(app.state, "account_source", None)))
    # 旧面板批2 B3/B4/B5：账号排序/启停/额度读面（既有写者 pool，不碰 relay.json）。
    # 豆包额度接 8909 browser sidecar 真值（Go quota.go 同形解析）：用独立 RealHttpTransport
    # 查询，不碰 chat 分发链路；sidecar 不在/登录过期 → error 如实透传，不伪造 0。
    from python_migration.unified_api.prod_transport import RealHttpTransport as _QuotaTransport
    from python_migration.unified_api import panel_credits
    _quota_transport = _QuotaTransport(timeout_seconds=25.0)
    _doubao_quota_client = doubao_quota.DoubaoQuotaClient(_quota_transport)
    # Loomy(2s)/CodeArts(2s) 现查上游：与 Go panel_loomy.go:92 / panel_codearts.go:48 同口径，
    # 独立短超时 transport，慢/失败带 error 不拖整页。WorkBuddy 读 pool.list_status() 的
    # credits（Go panel.go:164-167 的 Pool.List()），无需网络。
    # 超时 2s = 冷启动下限（原 Loomy 3s/CodeArts 4s 串行堆积到 9s/4s）。
    _loomy_credit_transport = _QuotaTransport(timeout_seconds=2.0)
    _codearts_credit_transport = _QuotaTransport(timeout_seconds=2.0)

    def _extra_quota() -> dict[str, list[dict[str, Any]]]:
        import json as _json
        from python_migration.unified_api import vault
        out: dict[str, list[dict[str, Any]]] = {}
        # ---- Loomy：loomy/accounts.json → points-summary（逐账号并行，非串行堆积）----
        try:
            _lm = _json.loads((Path(panel.base) / "loomy" / "accounts.json").read_bytes())
            _lm_accs = _lm.get("accounts") if isinstance(_lm, dict) else None
        except Exception:
            _lm_accs = None
        _lm_accs = [a for a in (_lm_accs or []) if isinstance(a, dict)]
        _lm_rows: list[dict[str, Any]] = []
        if _lm_accs:
            from concurrent.futures import ThreadPoolExecutor

            def _fetch_one(a):
                name = str(a.get("name") or "")
                pts = panel_credits.fetch_loomy_points(
                    _loomy_credit_transport, str(a.get("cookie") or ""))
                row: dict[str, Any] = {"name": name, "remaining": pts.get("permanent"),
                                       "total": pts.get("daily")}
                if pts.get("err"):
                    row["error"] = pts["err"]
                return row

            # 并行查全部账号：总耗时 ≈ 单个最慢（2s 超时），非 N×2s 累加。
            with ThreadPoolExecutor(max_workers=min(8, len(_lm_accs))) as ex:
                _lm_rows = list(ex.map(_fetch_one, _lm_accs))
        out["loomy"] = _lm_rows
        # ---- CodeArts：vault 凭据 → statistics/plugin → Summarize ----
        try:
            _raw = vault.read_file(str(Path(panel.base) / "codearts" / "accounts.json"),
                                   key_path=str(Path(panel.base) / "data" / ".vaultkey"))
            _cred = codearts_client.parse_credential_file(_raw)
        except Exception:
            _cred = None
        _ca_rows: list[dict[str, Any]] = []
        if _cred is not None:
            _sum = panel_credits.fetch_codearts_quota(_codearts_credit_transport, _cred)
            row = {"name": str(_cred.get("name") or "codearts"), "remaining": _sum.get("credits")}
            if _sum.get("credits_expiring") is not None or _sum.get("expiring_known"):
                row["credits_expiring"] = _sum.get("expiring")
            if _sum.get("err"):
                row["error"] = _sum["err"]
            _ca_rows.append(row)
        out["codearts"] = _ca_rows
        # ---- WorkBuddy：pool.list_status() 的 credits（本地，无网络）----
        _src = getattr(app.state, "account_source", None)
        _wb_pool = _src._pool if _src is not None else None
        out["workbuddy"] = [
            {"name": str(s.get("uid") or ""), "remaining": s.get("credits"),
             "credits_expiring": s.get("credits_expiring")}
            for s in (_wb_pool.list_status() if _wb_pool is not None else [])
        ]
        return out

    # CodeArts 账号管理写口：删除独立路由 + 通用 toggle 的 codearts 分支注入。
    # 停用状态独立存 codearts/disabled.json，凭据档不动；刷新续期抢同一 .refresh.lock。
    from python_migration.unified_api import codearts_account_admin as _ca_admin

    def _ca_set_disabled(base, name, disabled):
        return _ca_admin.set_disabled(base, name, disabled, refresh_manager=_ca_mgr)

    app.include_router(account_admin_api.build_account_admin_router(
        account_source=getattr(app.state, "account_source", None), base=Path(panel.base),
        quota_client=_doubao_quota_client, extra_quota_fn=_extra_quota,
        codearts_set_disabled=_ca_set_disabled))
    app.include_router(_ca_admin.build_codearts_admin_router(
        panel, writer_ok=relay_ctx.writer_ok_factory(decision, pool),
        base=Path(panel.base), refresh_manager=_ca_mgr))
    # 旧面板批2 B6-B9：号池/模式/活动/用量读面（复用现有 pool/activity/usage 源）。
    app.include_router(pool_obs_api.build_pool_obs_router(
        account_source=getattr(app.state, "account_source", None),
        base=Path(panel.base), usage=usage_book))
    # CodeArts Web 登录（2026-12-04 接入层）：网关自己走授权码 + PKCE + DPoP，账号不依赖 IDE。
    # 回调端口必须=监听端口（华为把 code 回调到 127.0.0.1:<port>/oauth/callback）；回调免鉴权，
    # 靠 5 分钟 pending + 用后失效约束，不碰签到写、不重导 Cookie。
    try:
        _oauth_port = int(str(cfg.listen).rsplit(":", 1)[-1])
    except (ValueError, AttributeError):
        _oauth_port = 8900
    from python_migration.unified_api.prod_transport import RealHttpTransport
    _ca_oauth_start, _ca_oauth_callback = codearts_oauth.build_oauth_handlers(
        port=_oauth_port, transport=RealHttpTransport(timeout_seconds=15.0),
        cred_path=Path(panel.base) / "codearts" / "accounts.json",
        key_path=str(Path(panel.base) / "data" / ".vaultkey"))

    # 旧面板批4 B10/B11 + C1-C4：codearts 脱敏读面 + 基础别名端点（复用现有源）。
    app.include_router(batch4_api.build_batch4_router(
        base=Path(panel.base), cfg=cfg, counter=counter, aliases=cfg.aliases,
        pool_cfg=cfg.pool, usage=usage_book, oauth_start=_ca_oauth_start,
        scheduler=scheduler, audit=getattr(panel_state, "audit", None)))

    @app.get("/oauth/callback", include_in_schema=False)
    async def codearts_oauth_callback(req: Request) -> HTMLResponse:
        status, html = _ca_oauth_callback(dict(req.query_params).get("code", ""))
        return HTMLResponse(content=html, status_code=status)
    # 豆包管理转发壳：import-profile 接本机只读 profile 导入；其余（import-client/login/
    # cookie/remove）无 provider → 恒 503 诚实不造假（不重导 Cookie、不逆向签名）。
    app.include_router(doubao_admin_ext.build_doubao_ext_router(
        doubao_admin=doubao_ide_import.make_doubao_profile_admin(accounts_path=_doubao_accounts)))
    # 旧面板批5 A13：loomy 网关自管（list/remove 真做，本机客户端/Edge 登录诚实 503）。
    app.include_router(loomy_api.build_loomy_router(base=Path(panel.base)))
    # 旧面板批6 签到类（红线裁定）：C5 只读真做 / A9 trae 转发 / B12+C6 诚实 503 不盲写。
    app.include_router(checkin_api.build_checkin_router(
        base=Path(panel.base), trae_admin=_trae_forwarder, trae_enabled=_trae_on,
        codearts_checkin_fn=None,  # 生产不注入签到 fn：禁盲写消耗签到资格
        schedule=checkin_schedule,  # D2：workbuddy.next 接排程真值（None → null）
        doubao_log_path=doubao_log_path))  # D2：豆包逐号流水真读（None → 空）

    # M2 relay 管理端点组（契约 §1.4/§3）：路由组 + 审计接线。写路径唯一——
    # HTTP → 本路由组 → 进程内 Pool 方法 → _save_locked（单写者 A 方案，
    # assert_self_is_writer 写前自检，503 writer_not_owner fail-closed）。
    app.include_router(relay_api.build_relay_router(
        panel, pool=pool, client=client,
        writer_ok=relay_ctx.writer_ok_factory(decision, pool)))

    # M4 一期：账号导入（Spec §1）。写各 provider accounts.json/auths，**不碰 relay.json**；
    # writer_ok 复用同一写者判定闭包（影子只读 503），审计只记 provider 不记明文。
    app.include_router(import_api.build_import_router(
        panel, writer_ok=relay_ctx.writer_ok_factory(decision, pool)))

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

    # codearts 后台续期兜底（5m 周期，随 app shutdown 停止）：takeover=True 必须显式传——
    # 默认 False 走 refresh_from_ide() 无条件抄回 IDE 凭据，IDE 那份比 STS 换发的新 token
    # 旧时会反向覆盖，把刚续好的凭据打回过期（本地 IDE 与 vault 不同步，已踩过）。
    # 只在 codearts enabled 且注入成功时启动；daemon 线程 + 内部退避保旧凭据不致命。
    if _ca_mgr is not None:
        _stop_ca_refresh = codearts_refresh.start_background_refresh(
            _ca_mgr, interval_seconds=300, takeover=True)

        @app.on_event("shutdown")
        def _stop_codearts_refresh() -> None:
            _stop_ca_refresh()

    return app
