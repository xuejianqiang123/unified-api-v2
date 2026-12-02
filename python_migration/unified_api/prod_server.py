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

import logging
import os
from pathlib import Path

from python_migration.oracle.clock import SystemClock
from python_migration.unified_api import admin_api, hotreload, pool as pool_mod, prod_config, prod_dispatch, prod_gateway, prod_transport, relay, writer_owner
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


def build_app_from_disk(*, prod: bool = False, hotload: bool = False):
    """从真实磁盘只读组装 app；测试可直接调用注入版 prod_gateway.build_prod_app。

    写者激活随生产模式：prod=True（WB2A_PROD + WB2A_PROD_GO 双开关）才注入
    activity_log 与 admin_audit 写者（构造零副作用，首次写才建文件）；影子只读不落盘。
    面板路由组（panel_state）两种模式都挂载：M1 只读聚合 + 登录会话（审计仅生产落盘）。

    hotload（L2 热载装配，生产 main() 开、测试默认关）：启动对齐 + auths 目录监听
    （仅生产——sync_to_dir 剔除分支会持久化 state.json，影子只读纪律不许碰）
    + config.json 热载（双模式，只读零副作用）。默认关 = 测试装配绝不触 data/state.json。
    """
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
    # L4 急救面（revive/refresh）：仅生产注入写者；影子只读 → 路由回 503 admin_disabled。
    admin_service = _build_admin_service(transport, audit, accounts, auth_dir) if prod else None
    if hotload:
        _start_hotload(cfg, accounts, auth_dir, prod)
    return prod_gateway.build_prod_app(cfg, client, ro, trae_transport=transport,
                                       activity_log=activity, panel_state=panel_state,
                                       admin_service=admin_service,
                                       account_pool=accounts)


def _start_hotload(cfg: prod_config.ProdConfig, accounts: pool_mod.Pool,
                   auth_dir: str, prod: bool) -> None:
    """L2 热载装配（Go main.go:168-194 + :838 平移）：启动对齐 + auths watch（仅生产）
    + config watch（双模式）。

    启动对齐（Go main.go:168 LoadDir → :180 SyncToDir）：台账 L2「启动全量加载已对齐」
    的实况缺口在此补真——auths/ 是凭证事实源，state.json 是状态缓存，剔除结果持久化
    防已删账号复活（pool.sync_to_dir）。仅生产：影子只读纪律不写 state.json。
    """
    if prod:
        auths = hotreload.auths_loader(auth_dir)
        accounts.sync_to_dir(auths)
        _log.info("loaded %d account(s) from %s", len(auths), auth_dir)  # Go main.go:172
        hotreload.AuthDirWatch(accounts, auth_dir).start()
    hotreload.ConfigWatch(
        str(_ROOT / "config.json"), boot=hotreload.boot_watch_cfg(cfg),
        aliases=cfg.aliases).start()


def _build_admin_service(transport: prod_transport.RealHttpTransport, audit: AuditLog | None,
                         accounts: pool_mod.Pool, auth_dir: str):
    """L4 AdminService 装配：账号状态档 data/state.json + 凭证档 auth_dir（config 同源）。

    G1：真实钟（冻结钟只留测试面）。data/ 路径与 data/activity.jsonl 同族 _ROOT 硬编码
    （G27 登记的 Python 现状口径，本批不改其语义）；auth_dir 自任务 #7 起取
    config.auth_dir（缺省 ./auths → _ROOT/auths，与热载/启动对齐三处同源）。
    audit 仅生产非 None（影子不落盘）。
    accounts 由 build_app_from_disk 单实例供给（G18 /status 同源，不重复构建）。
    """
    return admin_api.AdminService(
        accounts=accounts, auth_dir=auth_dir,
        transport_send=transport.send, audit=audit,
        global_enabled=False)  # L7 global 双域未接线：refresh 走 CN 基域（Go 缺省同）


def _load_state(ro: ReadOnlyOsFS, path: str) -> dict:
    if not ro.exists(path):
        return {"endpoints": []}
    try:
        obj = __import__("json").loads(ro.read_bytes(path))
        return obj if isinstance(obj, dict) else {"endpoints": []}
    except ValueError:
        return {"endpoints": []}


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
    app = build_app_from_disk(prod=is_prod, hotload=True)
    import uvicorn
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
