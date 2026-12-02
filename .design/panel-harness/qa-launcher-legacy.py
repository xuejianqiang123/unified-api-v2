# legacy 复用实证：qa-launcher 的派生启动器（测试侧产物，不改实现、不动 qa-launcher.py）
# 与 qa-launcher.py 差异：①shell_path 指向 panel/index.html（2026-12-01 换壳正位的 Go 旧面板壳）；
# ②端口默认 8948（避开 8947 影子实例与生产/调试端口）；③QA_DATA_COPY 副本取证开关
# （team-lead 2026-11-30 裁：截图取证走 A 变体=写副本不写真账）——设置该 env 时把
# data/ 全树 + 五池只读源快照到副本根，activity/audit 写者与 /requests 读端
# （state.base）一起指向副本：真账一本不动（mtime/668 基线天然保住，无还原步），
# 副本唯一写者=本影子实例。不设 env = 原影子只读（写者 None），行为与旧版逐字一致。
# 目的：把 legacy 前端原样挂在 Python 真后端上取证——「实际拿到什么/哪里断」。
import os
import shutil
import sys
from pathlib import Path

_ROOT = Path(r"D:\AI-Workspaces\unified-api\unified-api-v2")
sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import prod_config, prod_gateway, prod_transport, relay  # noqa: E402
from python_migration.unified_api.activity_log import ActivityLog  # noqa: E402
from python_migration.unified_api.panel.audit import AuditLog  # noqa: E402
from python_migration.unified_api.panel.gate import build_panel_state  # noqa: E402
from python_migration.unified_api.testkit import ReadOnlyOsFS  # noqa: E402

PORT = int(os.environ.get("QA_PORT", "8948"))
assert PORT not in (8000, 8900, 8909), "禁止绑定既有生产/调试端口"

# 副本快照清单：data/ 全树（activity/audit/relay/.vaultkey…）+ 五池只读源
# （views._SOURCES）——state.base 同时供 /requests 流水与 /accounts 五池聚合，
# 只快照 data/ 会把 Provider 表打成全「读不到」，池源必须一并入副本。
_SNAP_FILES = (
    "trae/data/accounts.json",
    "doubao2api/accounts.json",
    "loomy/accounts.json",
    "codearts/accounts.json",
)


def _snapshot(copy_root: Path) -> Path:
    if copy_root.exists():
        shutil.rmtree(copy_root)
    shutil.copytree(_ROOT / "data", copy_root / "data")  # copy2 保 mtime（updated_at 真值）
    for rel in _SNAP_FILES:
        dst = copy_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_ROOT / rel, dst)
    return copy_root


def _load_state(ro, path):
    if not ro.exists(path):
        return {"endpoints": []}
    try:
        obj = __import__("json").loads(ro.read_bytes(path))
        return obj if isinstance(obj, dict) else {"endpoints": []}
    except ValueError:
        return {"endpoints": []}


def main():
    copy_env = os.environ.get("QA_DATA_COPY", "").strip()
    data_root = _snapshot(Path(copy_env)) if copy_env else _ROOT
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
    activity = ActivityLog(data_root / "data" / "activity.jsonl") if copy_env else None
    audit = AuditLog(data_root / "data" / "admin_audit.log") if copy_env else None
    panel_state = build_panel_state(
        cfg, audit=audit, base=data_root,
        shell_path=_ROOT / "python_migration" / "unified_api" / "panel" / "index.html",
        allowed_hosts=frozenset({f"127.0.0.1:{PORT}", f"localhost:{PORT}"}))
    app = prod_gateway.build_prod_app(cfg, client, ro, trae_transport=transport,
                                      activity_log=activity, panel_state=panel_state)
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
