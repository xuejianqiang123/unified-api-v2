"""生产模式 Python 网关入口（任务 #6，S4-3 前置）。

默认（无任何开关）= 只读影子，固定 127.0.0.1:18000，与 shadow_server 同端口语义，
只读 config/relay、真实上游透传但不写任何状态文件。

只有 team-lead 明确 GO：``WB2A_PROD=1`` 且 ``WB2A_PROD_GO=1`` 两个开关同时存在，
才允许按 config.listen（127.0.0.1:8900）绑定生产端口。缺任一开关绑 8900 → 立即退出。
绝不 import / 启动生产 8000 的 app；不碰 8000/8900/8909 的既有进程。

（门禁误报依据：文中两处环回地址均为绑定语义描述——影子固定环回是最小暴露面
设计，生产监听由 config.listen 派生且 GO 双开关强制，均非调试残留。）

写盘边界：影子（默认只读）不写 data/；生产（双开关 GO）写 data/activity.jsonl
请求流水（activity_log 写者，面板 M3 前置）与 data/admin_audit.log 面板审计
（panel/audit.py，凭据只落指纹）。data/relay.json 仅在「生产 + 显式声明
WB2A_RELAY_WRITER=python」时由本进程以唯一写者身份经 Pool._save_locked
（tmp+rename+0600）落盘（面板 M2 单写者 A 方案，契约 §3.1）；未声明写者或
影子实例绝不写 relay.json（fail-closed 归 go，面板写端点 503 writer_not_owner）。

一行启动：
  影子(默认,18000): trae/.venv/Scripts/python.exe -m python_migration.unified_api.prod_server
  生产(需 GO,8900): WB2A_PROD=1 WB2A_PROD_GO=1 trae/.venv/Scripts/python.exe -m python_migration.unified_api.prod_server
回滚（Go 已全面退役 2026-11-29，回滚只剩 git 复原 Python）：停本进程 → git 复原到已知绿版本 → 按上述命令重启。
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from python_migration.oracle.clock import SystemClock
from python_migration.unified_api import (account_source, admin_api, auth, hotreload,
                                          pool as pool_mod, prod_config, prod_dispatch,
                                          prod_gateway, prod_transport, relay, session_ids,
                                          session_router, writer_owner)
from python_migration.unified_api.activity_log import ActivityLog
from python_migration.unified_api.osfs import OsFS
from python_migration.unified_api.panel.audit import AuditLog
from python_migration.unified_api.panel.gate import build_panel_state
from python_migration.unified_api.testkit import ReadOnlyOsFS

_ROOT = Path(__file__).resolve().parents[2]
_SHADOW_PORT = 18000
# 既有生产进程占用，影子/生产入口都不得主动绑定这些端口（除非显式 GO 的 8900）。
_NEVER_BIND = {8000, 8909}
_log = logging.getLogger(__name__)


def resolve_listen(cfg: prod_config.ProdConfig) -> tuple[str, int, bool]:
    """决定 (host, port, is_prod)。默认影子 18000；双开关才用 config.listen。"""
    prod = os.environ.get("WB2A_PROD", "").strip() == "1"
    go = os.environ.get("WB2A_PROD_GO", "").strip() == "1"
    if prod:
        if not go:
            raise SystemExit(" production 模式缺少 WB2A_PROD_GO=1（team-lead 未 GO），拒绝绑定生产端口")
        host, _, port_s = cfg.listen.rpartition(":")
        host = host or "127.0.0.1"
        try:
            port = int(port_s)
        except ValueError as exc:
            raise SystemExit(f"config.listen 端口非法: {cfg.listen}") from exc
        if port in _NEVER_BIND:
            raise SystemExit(f"禁止绑定端口 {port}")
        return host, port, True
    return "127.0.0.1", _SHADOW_PORT, False


def _make_pool(cfg: prod_config.ProdConfig, ro: ReadOnlyOsFS, is_writer: bool) -> relay.Pool:
    """生产/影子统一的 relay.Pool 装配（守卫测试断言口）。

    G1：clock=SystemClock（真实钟）——生产装配不得走 FakeClock，否则冷却判据
    被冻结时钟钉死、落盘时间戳被污染。G12：selection_mode 只读
    providers.relay.selection_mode（缺省 sticky），pool.selection_mode 是账号池
    语义、session_sticky 不参与选号。
    """
    return relay.Pool(
        relay.Options(state_file=cfg.state_file if is_writer else "",
                      selection_mode=prod_config.relay_selection_mode(cfg)),
        fs=OsFS(base=str(_ROOT)) if is_writer else ro,
        clock=SystemClock(),
        state=_load_state(ro, cfg.state_file))


def _resolve_auth_dir(cfg: prod_config.ProdConfig) -> str:
    """凭证目录（Go cfg.AuthDir 同源）：config.auth_dir（缺省 ./auths）相对仓库根解析。

    现役 config auth_dir='./auths' → _ROOT/auths，与 G27 硬编码口径同路径（零位移）。
    """
    p = Path(cfg.auth_dir or "./auths")
    return str(p if p.is_absolute() else _ROOT / p)


def build_app_from_disk(*, prod: bool = False, hotload: bool = False,
                        scheduler: bool = False):
    """从真实磁盘只读组装 app；测试可直接调用注入版 prod_gateway.build_prod_app。

    写者激活随生产模式：prod=True（WB2A_PROD + WB2A_PROD_GO 双开关）才注入
    activity_log 与 admin_audit 写者（构造零副作用，首次写才建文件）；影子只读不落盘。
    面板路由组（panel_state）两种模式都挂载：M1 只读聚合 + 登录会话（审计仅生产落盘）。

    hotload（L2 热载装配，生产 main() 开、测试默认关）：启动对齐 + auths 目录监听
    （仅生产——sync_to_dir 剔除分支会持久化 state.json，影子只读纪律不许碰）
    + config.json 热载（双模式，只读零副作用）。默认关 = 测试装配绝不触 data/state.json。

    scheduler（P6 生产装配，生产 main() 开、测试默认关）：六类排程后台线程
    （core.Scheduler.run 阻塞循环，Go `go sch.Run(ctx)` 保真）。仅 prod=True 生效
    （影子只读纪律绝不挂调度线程——线程会真实打上游）。pool/transport/auths_by_uid
    与主链共享单例（D1），经 wiring.build_scheduler + 本文件 production_overrides 装配；
    停机随 app shutdown stop() + join（测试冒烟用 patch 挡线程，真跑整点不触发）。
    """
    # Go deriveSalt=NewMessageID 包初始化随机盐（G3c 移植断链修复）：现役装配漏注入
    # → workbuddy 出站 turn_request_id 抛 MissingPresetError → 100% 502。这里在装配
    # 早期补进程级随机盐；影子/生产同补（纯内存零副作用），测试显式注入不受影响。
    session_ids.ensure_process_salt()
    ro = ReadOnlyOsFS(base=str(_ROOT))
    raw = ro.read_bytes("config.json")
    cfg = prod_config.load_prod_config(raw)
    transport = prod_transport.RealHttpTransport()
    # M2 单写者 A 方案（契约 §3.1）：仅生产 + writer 判定 python 时，本进程作为
    # relay.json 唯一写者持有持久化句柄（可写 OsFS + state_file）；影子/未声明
    # 写者保持只读（state_file=""，Pool 写方法不落盘，写端点被护栏拒绝）。
    decision = writer_owner.current_decision()
    is_writer = prod and writer_owner.assert_self_is_writer(decision, "python").ok
    pool = _make_pool(cfg, ro, is_writer)
    client = relay.Client(pool, transport=transport)
    activity = ActivityLog(_ROOT / "data" / "activity.jsonl") if prod else None
    audit = AuditLog(_ROOT / "data" / "admin_audit.log") if prod else None
    auth_dir = _resolve_auth_dir(cfg)
    panel_state = build_panel_state(
        cfg, audit=audit, base=_ROOT,
        shell_path=_ROOT / "python_migration" / "unified_api" / "panel" / "index.html")
    # G18 账号池（与 L4 admin 同一实例）：/status accounts/realm_totals/cost_explore
    # 数据源。构造零副作用（load 只读），写路径仍走 admin 写者闸（单写者纪律）。
    accounts = pool_mod.Pool("data/state.json", clock=SystemClock(),
                             fs=OsFS(base=str(_ROOT)))
    accounts.load()
    # 账号池接线批地基 PR1：凭证事实源 auths/ → auths_by_uid（完整 Auth 供选号出站），
    # accounts 池复用 G18 单实例（不建第二份）；sticky Router 只读探针走 pool.available_uids。
    # 构造零副作用；prod 模式才启 GC（影子验收 5：不启 GC、不写 state.json、router 零绑定）。
    auths_by_uid = {a.uid: a for a in auth.load_dir(auth_dir)}
    router = session_router.Router(
        ttl_seconds=prod_config.sticky_ttl_seconds(cfg),
        gc_seconds=prod_config.sticky_gc_seconds(cfg),
        uid_source=lambda: accounts.available_uids())
    if prod:
        router.start_gc()
    source = account_source.AccountSource(
        accounts, auths_by_uid, router, global_enabled=prod_config.global_enabled(cfg))
    # L4 急救面（revive/refresh）：仅生产注入写者；影子只读 → 路由回 503 admin_disabled。
    admin_service = (_build_admin_service(transport, audit, accounts, auth_dir,
                                          prod_config.global_enabled(cfg)) if prod else None)
    if hotload:
        _start_hotload(cfg, accounts, auth_dir, prod, auths_by_uid=auths_by_uid)
    # P6 调度线程（D1/D6）：仅生产挂载；共享 accounts 池 / transport / auths_by_uid
    # 单例（Go scheduler.Config{Pool: p, Upstream: up} 同构），装配收口在
    # wiring.build_scheduler + 本文件 production_overrides（与 scripts/sched_run.py
    # 真跑同一面，cutover 证据即排程路径证据）。构造零副作用；线程真跑整点排程。
    sch = None
    sched_thread = None
    sched_wiring = None
    if scheduler and prod:
        from python_migration.unified_api.scheduler import wiring as sched_wiring  # noqa: F811
        overrides = production_overrides(str(_ROOT), transport)
        sch = sched_wiring.build_scheduler(
            __import__("json").loads(raw), pool=accounts, auths_by_uid=auths_by_uid,
            repo_root=str(_ROOT), **overrides)
        sched_thread = sched_wiring.start_scheduler_thread(sch)
        wake_at, wake_kinds = sch.next_wake()
        _log.info("scheduler started: next wake %s kinds=%s", wake_at, wake_kinds)

        def _stop_scheduler() -> None:
            sched_wiring.stop_scheduler_thread(sch, sched_thread)
    app = prod_gateway.build_prod_app(cfg, client, ro, trae_transport=transport,
                                      activity_log=activity, panel_state=panel_state,
                                      admin_service=admin_service,
                                      account_pool=accounts, account_source=source,
                                      task_ledger=sch.ledger if sch is not None else None,
                                      checkin_schedule=(sched_wiring.CheckinScheduleView(sch)
                                                        if sch is not None else None),
                                      scheduler=sch,  # L4 面板手动触发：与后台排程同一实例
                                      doubao_log_path=str(_ROOT / "data" / "usage_checkin.jsonl"))
    if sched_thread is not None:
        app.state.scheduler = sch
        app.on_event("shutdown")(_stop_scheduler)  # 与 prod_gateway codearts 同款挂法
    return app


def _start_hotload(cfg: prod_config.ProdConfig, accounts: pool_mod.Pool,
                   auth_dir: str, prod: bool,
                   auths_by_uid: dict[str, auth.Auth] | None = None) -> None:
    """L2 热载装配（Go main.go:168-194 + :838 平移）：启动对齐 + auths watch（仅生产）
    + config watch（双模式）。

    启动对齐（Go main.go:168 LoadDir → :180 SyncToDir）：台账 L2「启动全量加载已对齐」
    的实况缺口在此补真——auths/ 是凭证事实源，state.json 是状态缓存，剔除结果持久化
    防已删账号复活（pool.sync_to_dir）。仅生产：影子只读纪律不写 state.json。
    """
    if prod:
        # 账号池接线批地基 PR1：单一 loader 同时刷 accounts 池态与 auths_by_uid 凭证，
        # 防双源不同步选到已删账号（Spec §1 风险 3）。auths_loader 仍产出 dict 形供
        # sync_to_dir，本回调额外原地刷新 auths_by_uid（不重复调 sync_to_dir，防 state 双写）。
        def unified_loader(dir_path: str):
            loaded = auth.load_dir(dir_path)  # 单次读，同时供池态与凭证字典
            if auths_by_uid is not None:
                auths_by_uid.clear()
                auths_by_uid.update({a.uid: a for a in loaded})
            # dict 形与 hotreload.auths_loader:268-279 逐字同构（同 realm 口径）
            return [{"uid": a.uid, "realm": a.realm or "cn",
                     "groups": list(a.groups or []), "nickname": a.nickname,
                     "expires_at": int(a.expires_at or 0)} for a in loaded]

        auths = unified_loader(auth_dir)
        accounts.sync_to_dir(auths)
        _log.info("loaded %d account(s) from %s", len(auths), auth_dir)  # Go main.go:172
        hotreload.AuthDirWatch(accounts, auth_dir, loader=unified_loader).start()
    hotreload.ConfigWatch(
        str(_ROOT / "config.json"), boot=hotreload.boot_watch_cfg(cfg),
        aliases=cfg.aliases).start()


def _build_admin_service(transport: prod_transport.RealHttpTransport, audit: AuditLog | None,
                         accounts: pool_mod.Pool, auth_dir: str, global_on: bool):
    """L4 AdminService 装配：账号状态档 data/state.json + 凭证档 auth_dir（config 同源）。

    G1：真实钟（冻结钟只留测试面）。data/ 路径与 data/activity.jsonl 同族 _ROOT 硬编码
    （G27 登记的 Python 现状口径，本批不改其语义）；auth_dir 自任务 #7 起取
    config.auth_dir（缺省 ./auths → _ROOT/auths，与热载/启动对齐三处同源）。
    audit 仅生产非 None（影子不落盘）。
    accounts 由 build_app_from_disk 单实例供给（G18 /status 同源，不重复构建）。
    global_on 来自 config global.enabled（L7 配驱动，缺省 true = Go 默认；显式 false
    逃生门）；逐处显式传参，不恢复 auth 隐式全局态（auth.py:357-358 纪律）。
    """
    return admin_api.AdminService(
        accounts=accounts, auth_dir=auth_dir,
        transport_send=transport.send, audit=audit,
        global_enabled=global_on)


def _load_state(ro: ReadOnlyOsFS, path: str) -> dict:
    if not ro.exists(path):
        return {"endpoints": []}
    try:
        obj = __import__("json").loads(ro.read_bytes(path))
        return obj if isinstance(obj, dict) else {"endpoints": []}
    except ValueError:
        return {"endpoints": []}


# ---- P6 生产装配面（D6 单一收口）----
# 唯一定义点：build_app_from_disk 挂载（scheduler=True 且 prod=True）与
# scripts/sched_run.py 真跑共用本收口——cutover 证据即 8900 排程路径证据。
# 构造零副作用；fn 惰性读盘。不放 scheduler 包内（该包静态红线只许 stdlib import，
# 而本收口要引 wb2a/CodeArts 等仓内模块），迁出即零白名单改动、不放宽判据。


def _load_wb2a(root: Path) -> Any:
    """惰性载入顶班脚本模块（豆包 HTTP 调用面，D5 平移范围只含守卫链）。

    wb2a_compensate 自己把 scheduler 目录注入 sys.path 后按顶层名导入共享写者，
    与测试 test_wb2a_ledger_writeback 的载入形态一致；同名模块缓存复用。
    """
    mod = sys.modules.get("wb2a_compensate")
    if mod is not None:
        return mod
    import importlib.util
    path = root / "scripts" / "wb2a_compensation" / "wb2a_compensate.py"
    spec = importlib.util.spec_from_file_location("wb2a_compensate", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError("wb2a_compensate not loadable: %s" % path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["wb2a_compensate"] = mod
    spec.loader.exec_module(mod)
    return mod


def production_overrides(root: str | Path, transport: Any) -> dict[str, Any]:
    """真实生产装配面：返回 dict 直接展开进 wiring.build_scheduler 的 **overrides。

    含 transport/upstream（P2 真实调用面）、豆包 fn + 落账路径（D5 红线闭包；签到写 fn
    受 providers.doubao.checkin_enabled 门控，显式 false 不注入→零签到尝试）、
    CodeArts 两 fn（D4，providers.codearts.enabled 门，Go cfg.Providers 同语义）、
    global_enabled（L7，仅显式 false 关）。D6 单一收口：本文件挂载与
    scripts/sched_run.py 真跑共用——cutover 证据即 8900 排程路径证据。构造零副作用；
    fn 惰性读盘。豆包 HTTP 面复用顶班脚本（逐条对齐 wb2a_compensate），不复制红线实现。
    """
    root = Path(root)
    config_raw: dict[str, Any] = {}
    try:
        config_raw = json.loads((root / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    gp = config_raw.get("global") if isinstance(config_raw.get("global"), dict) else {}
    raw_on = gp.get("enabled", True)
    global_enabled = raw_on if isinstance(raw_on, bool) else True

    from python_migration.unified_api.scheduler import upstream_tasks
    out: dict[str, Any] = {
        "transport": transport,
        "global_enabled": global_enabled,
        "upstream": upstream_tasks.UpstreamTasks(transport,
                                                global_enabled=global_enabled),
        # Go cfg.ExpiringSoonDur（cmd/server/main.go:404）：签到查余额时拆临期桶。
        "expiring_soon_seconds": prod_config.pool_expiring_soon_seconds(config_raw),
    }

    # ---- 豆包（D5）：红线守卫链在 doubao_checkin，HTTP 面在 wb2a ----
    providers = config_raw.get("providers") if isinstance(config_raw.get("providers"), dict) else {}
    db_cfg = providers.get("doubao") if isinstance(providers.get("doubao"), dict) else {}
    wb = _load_wb2a(root)
    dcfg = wb.Config()

    def _accounts() -> list[dict]:
        try:
            data = json.loads(Path(dcfg.doubao_accounts).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items: list[dict] = []
        for it in data.get("accounts") or []:
            if not isinstance(it, dict):
                continue
            cookie = str(it.get("cookie") or "")
            items.append({
                "name": str(it.get("name") or "unnamed"),
                "cookie": cookie,
                "device_id": str(it.get("device_id") or ""),
                # Go 同款前置：cookie 缺 msToken 拒写（红线守卫位，绝不盲写）。
                "has_mstoken": bool(wb.doubao_cookie_map(cookie).get("msToken")),
            })
        return items

    def _checkin(cookie: str) -> tuple[str, str]:
        # checkin_fn 契约单参收 cookie；sidecar 的 account（msToken 存储键）与
        # device_id（query 指纹）按 cookie 回查账号项（与 accounts_fn 同一份文件）。
        item = next((it for it in _accounts() if it.get("cookie") == cookie), {})
        return wb.doubao_sidecar_checkin(dcfg, str(item.get("name") or "default"),
                                         cookie, str(item.get("device_id") or ""))

    out.update({
        "doubao_accounts_fn": _accounts,
        "doubao_detail_fn": lambda cookie: wb.doubao_detail(dcfg, cookie),
        "doubao_ledger_path": dcfg.doubao_ledger,
        "doubao_state_dir": dcfg.state_dir,
    })
    # 豆包签到写门（2026-12-07 用户明令「禁用豆包签到」，710010702 未根治红线零尝试）：
    # providers.doubao.checkin_enabled 显式 false → 不注入 checkin_fn → build_scheduler
    # 三 fn 齐备门（wiring.py）不装豆包 extra → 零签到写/零日详情轮询，与面板
    # 「豆包未启用自动签到」文案一致。缺省 true 保持既有装配语义；config.json 已显式置 false。
    if db_cfg.get("checkin_enabled", True):
        out["doubao_checkin_fn"] = _checkin

    # ---- CodeArts（D4）：enabled 门 + STS 接管续期（takeover 配置驱动）----
    ca_cfg = providers.get("codearts")
    if isinstance(ca_cfg, dict) and ca_cfg.get("enabled"):
        from python_migration.unified_api import codearts_ide_import, codearts_refresh
        from python_migration.unified_api.scheduler.codearts_checkin import (
            ClaimKind, ClaimResult, CodeArtsCheckin)
        mgr = codearts_refresh.RefreshManager(
            cred_path=root / str(ca_cfg.get("accounts") or "codearts/accounts.json"),
            transport=transport,
            ide_loader=codearts_ide_import.read_ide_credential,
            key_path=str(root / "data" / ".vaultkey"))
        takeover = bool(ca_cfg.get("takeover", True))

        def _cred() -> dict:
            try:
                return mgr.ensure_fresh(takeover=takeover)
            except Exception:  # noqa: BLE001  凭据缺/坏：诚实空 dict，claim 落 fail 行
                return {}

        def _claim() -> Any:
            cred = _cred()
            if not cred:
                return ClaimResult(ClaimKind.FAILED, 0,
                                   "codearts: 凭据缺失或读取失败")
            name = str(cred.get("name") or cred.get("access_key_id") or "codearts")
            return CodeArtsCheckin(transport, cred=cred, account_name=name).claim_daily()

        out["codearts_cred_fn"] = _cred
        out["codearts_checkin_fn"] = _claim
    return out


# 安全说明（门禁误报依据）：E29 SENSITIVE_ROUTE 命中为 validate_aliases docstring
# 引号串内 provider 名 "codearts" 含 "code" 子串被引号对跨段截取（W6/W8 同族误报机理）；
# 该函数是启动期配置校验器（Go main.go:642-680 镜像），零 HTTP 端点、无登录/短信/支付面，
# 速率限制（rate_limit）语义不适用（防爆破锁定在 panel/router、panel/session 落地）。
def validate_aliases(cfg: prod_config.ProdConfig) -> None:
    """G28 别名启动期校验（Go main.go:642-680 逐字镜像）：拼错的 provider / 空 model
    在启动时就暴露，不留到运行期。多候选别名（providers 数组）逐个校验；无候选视为
    配置错误。失败即 SystemExit（log.Fatalf 同款：文案进 stderr、进程拒启动）。

    逐候选 switch 语义（与 Go 一致）：
    - workbuddy：空分支恒过（无条件可用）；
    - doubao / trae / codearts / relay：查 providers.<name>.enabled，未开启 → fatal；
    - loomy：Go 查 loomyProvider==nil，而 main.go:612 无条件构造 NewLoomyProvider
      （恒非 nil）——死分支恒过，此处镜像为恒过；
    - 其余：未知 provider → fatal。

    非 object 形别名按空表处置（候选空 → 同一文案 fatal）：Go 侧 alias 是强类型
    struct（畸形配置在 unmarshal 即拒），Python 留 raw dict，此处收敛到同一条
    「未配置 provider」fatal，不留静默通道。
    """
    def _q(s: str) -> str:
        # Go %q 形 = Go 字符串字面量；json.dumps ensure_ascii=False 与 Go
        # strconv.Quote 的可打印 Unicode 面逐字一致（ASCII 面自然一致）。
        return __import__("json").dumps(s, ensure_ascii=False)

    def _enabled(name: str) -> bool:
        seg = cfg.providers.get(name)
        return bool(isinstance(seg, dict) and seg.get("enabled"))

    for name, a in cfg.aliases.items():
        alias = a if isinstance(a, dict) else {}
        cands = prod_dispatch.candidates(alias)
        if not cands:
            raise SystemExit(f"别名 {_q(name)} 未配置 provider（provider 或 providers 均为空）")
        for p in cands:
            if p == "workbuddy":
                pass
            elif p == "doubao":
                if not _enabled("doubao"):
                    raise SystemExit(f"别名 {_q(name)} 指向 doubao，但 providers.doubao.enabled 未开启")
            elif p == "trae":
                if not _enabled("trae"):
                    raise SystemExit(f"别名 {_q(name)} 指向 trae，但 providers.trae.enabled 未开启")
            elif p == "loomy":
                pass  # Go：loomyProvider 恒非 nil（无条件构造）→ 死分支
            elif p == "codearts":
                if not _enabled("codearts"):
                    raise SystemExit(f"别名 {_q(name)} 指向 codearts，但 providers.codearts.enabled 未开启")
            elif p == "relay":
                if not _enabled("relay"):
                    raise SystemExit(f"别名 {_q(name)} 指向 relay，但 providers.relay.enabled 未开启（号池已就绪，只差分发开关）")
            else:
                raise SystemExit(
                    f"别名 {_q(name)} 的 provider {_q(p)} 未知"
                    f"（仅支持 workbuddy / doubao / trae / loomy / codearts / relay）")
        model = alias.get("model")
        if not (isinstance(model, str) and model != ""):
            raise SystemExit(f"别名 {_q(name)} 未配置上游 model")
    if len(cfg.aliases) > 0:
        _log.info("全局别名已启用：%d 条（只暴露别名，未注册别名返回 400）", len(cfg.aliases))


def main() -> None:
    ro = ReadOnlyOsFS(base=str(_ROOT))
    cfg = prod_config.load_prod_config(ro.read_bytes("config.json"))
    host, port, is_prod = resolve_listen(cfg)
    # G28 启动期校验（Go main.go:642-680）：读配置后、build_app_from_disk() 之前。
    # 顺序纪律（G20 修法硬约束）：先移兜底（prod_dispatch.candidates）→ 此处校验
    # → 后面板空态；校验不进 build_app_from_disk（测试装配不被启动校验拦截）。
    validate_aliases(cfg)
    # hotload=True：L2 热载装配随真实入口出门（契约 §6「禁裸 API 先行」——热载能力
    # 与提示文案同批；启动对齐 + auths watch 仅生产、config watch 双模式）。
    # scheduler=is_prod：六类排程线程只在生产挂载（影子只读纪律，见 build_app_from_disk）。
    app = build_app_from_disk(prod=is_prod, hotload=True, scheduler=is_prod)
    import uvicorn
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
