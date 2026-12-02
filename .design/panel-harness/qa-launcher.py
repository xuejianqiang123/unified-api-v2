# QA 段2 E2E 临时启动器（测试侧产物，不改实现）：
# 与 prod_server.build_app_from_disk 同构组装，仅两处差异：
#   1) 绑定 QA_PORT（临时端口，严禁 8900/8000/8909）；
#   2) allowed_hosts 显式按 QA_PORT 派生（gate.py 文档化的同构泛化，
#      否则影子实例白名单是 cfg.listen 的 8900，浏览器 Host 对不上全 404）。
# 影子只读：activity/audit 写者不注入（prod=False），不落盘。
import os
import sys
from pathlib import Path

_ROOT = Path(r"D:\AI-Workspaces\unified-api\unified-api-v2")
sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import prod_config, prod_gateway, prod_transport, relay  # noqa: E402
from python_migration.unified_api.panel.gate import build_panel_state  # noqa: E402
from python_migration.unified_api.testkit import ReadOnlyOsFS  # noqa: E402

PORT = int(os.environ.get("QA_PORT", "8947"))
assert PORT not in (8000, 8900, 8909), "禁止绑定既有生产/调试端口"


def _load_state(ro, path):
    if not ro.exists(path):
        return {"endpoints": []}
    try:
        obj = __import__("json").loads(ro.read_bytes(path))
        return obj if isinstance(obj, dict) else {"endpoints": []}
    except ValueError:
        return {"endpoints": []}


def main():
    ro = ReadOnlyOsFS(base=str(_ROOT))
    cfg = prod_config.load_prod_config(ro.read_bytes("config.json"))
    transport = prod_transport.RealHttpTransport()
    pool = relay.Pool(
        relay.Options(state_file="",
                      selection_mode="sticky" if cfg.session_sticky.get("enabled")
                      else cfg.pool.get("selection_mode", "")),
        fs=ro, clock=__import__("python_migration.oracle.clock", fromlist=["FakeClock"]).FakeClock(),
        state=_load_state(ro, cfg.state_file))
    client = relay.Client(pool, transport=transport)
    panel_state = build_panel_state(
        cfg, audit=None, base=_ROOT,
        shell_path=_ROOT / "python_migration" / "unified_api" / "panel" / "index.html",
        allowed_hosts=frozenset({f"127.0.0.1:{PORT}", f"localhost:{PORT}"}))
    app = prod_gateway.build_prod_app(cfg, client, ro, trae_transport=transport,
                                      activity_log=None, panel_state=panel_state)
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
