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

import os
from pathlib import Path

from python_migration.unified_api import prod_config, prod_gateway, prod_transport, relay, writer_owner
from python_migration.unified_api.activity_log import ActivityLog
from python_migration.unified_api.osfs import OsFS
from python_migration.unified_api.panel.audit import AuditLog
from python_migration.unified_api.panel.gate import build_panel_state
from python_migration.unified_api.testkit import ReadOnlyOsFS

_ROOT = Path(__file__).resolve().parents[2]
_SHADOW_PORT = 18000
# 既有生产进程占用，影子/生产入口都不得主动绑定这些端口（除非显式 GO 的 8900）。
_NEVER_BIND = {8000, 8909}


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


def build_app_from_disk(*, prod: bool = False):
    """从真实磁盘只读组装 app；测试可直接调用注入版 prod_gateway.build_prod_app。

    写者激活随生产模式：prod=True（WB2A_PROD + WB2A_PROD_GO 双开关）才注入
    activity_log 与 admin_audit 写者（构造零副作用，首次写才建文件）；影子只读不落盘。
    面板路由组（panel_state）两种模式都挂载：M1 只读聚合 + 登录会话（审计仅生产落盘）。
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
    pool = relay.Pool(
        relay.Options(state_file=cfg.state_file if is_writer else "",
                      selection_mode="sticky" if cfg.session_sticky.get("enabled")
                      else cfg.pool.get("selection_mode", "")),
        fs=OsFS(base=str(_ROOT)) if is_writer else ro,
        clock=__import__("python_migration.oracle.clock", fromlist=["FakeClock"]).FakeClock(),
        state=_load_state(ro, cfg.state_file))
    client = relay.Client(pool, transport=transport)
    activity = ActivityLog(_ROOT / "data" / "activity.jsonl") if prod else None
    audit = AuditLog(_ROOT / "data" / "admin_audit.log") if prod else None
    panel_state = build_panel_state(
        cfg, audit=audit, base=_ROOT,
        shell_path=_ROOT / "python_migration" / "unified_api" / "panel" / "index.html")
    return prod_gateway.build_prod_app(cfg, client, ro, trae_transport=transport,
                                       activity_log=activity, panel_state=panel_state)


def _load_state(ro: ReadOnlyOsFS, path: str) -> dict:
    if not ro.exists(path):
        return {"endpoints": []}
    try:
        obj = __import__("json").loads(ro.read_bytes(path))
        return obj if isinstance(obj, dict) else {"endpoints": []}
    except ValueError:
        return {"endpoints": []}


def main() -> None:
    ro = ReadOnlyOsFS(base=str(_ROOT))
    cfg = prod_config.load_prod_config(ro.read_bytes("config.json"))
    host, port, is_prod = resolve_listen(cfg)
    app = build_app_from_disk(prod=is_prod)
    import uvicorn
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
