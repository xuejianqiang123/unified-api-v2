"""生产模式 Python 网关入口（任务 #6，S4-3 前置）。

默认（无任何开关）= 只读影子，固定 127.0.0.1:18000，与 shadow_server 同端口语义，
只读 config/relay、真实上游透传但不写任何状态文件。

只有 team-lead 明确 GO：``WB2A_PROD=1`` 且 ``WB2A_PROD_GO=1`` 两个开关同时存在，
才允许按 config.listen（127.0.0.1:8900）绑定生产端口。缺任一开关绑 8900 → 立即退出。
绝不 import / 启动生产 8000 的 app；不碰 8000/8900/8909 的既有进程；不写 data/。

一行启动：
  影子(默认,18000): trae/.venv/Scripts/python.exe -m python_migration.unified_api.prod_server
  生产(需 GO,8900): WB2A_PROD=1 WB2A_PROD_GO=1 trae/.venv/Scripts/python.exe -m python_migration.unified_api.prod_server
回滚到 Go：停本进程 → 由 DevOps 按 runbook 重启 8900 的 unified-api-v2.exe（见 handoff 文档）。
"""
from __future__ import annotations

import os
from pathlib import Path

from python_migration.unified_api import prod_config, prod_gateway, prod_transport, relay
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
    """从真实磁盘只读组装 app；测试可直接调用注入版 prod_gateway.build_prod_app。"""
    ro = ReadOnlyOsFS(base=str(_ROOT))
    raw = ro.read_bytes("config.json")
    cfg = prod_config.load_prod_config(raw)
    transport = prod_transport.RealHttpTransport()
    pool = relay.Pool(
        relay.Options(state_file="",
                      selection_mode="sticky" if cfg.session_sticky.get("enabled")
                      else cfg.pool.get("selection_mode", "")),
        fs=ro, clock=__import__("python_migration.oracle.clock", fromlist=["FakeClock"]).FakeClock(),
        state=_load_state(ro, cfg.state_file))
    client = relay.Client(pool, transport=transport)
    return prod_gateway.build_prod_app(cfg, client, ro, trae_transport=transport)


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
