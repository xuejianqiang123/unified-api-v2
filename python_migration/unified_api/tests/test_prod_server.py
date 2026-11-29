"""prod_server 启动契约（QA advisory）：端口被占用时第二个实例必须干净自退。

封闭性（hermetic）：测试自行占用一个临时空闲端口并注入 config.listen；
绝不触碰 8900/8000/8909 真实端口、绝不 spawn 真实生产进程、不读真实 config.json。
启动路径全程跑在守护工作线程内（uvicorn 对非主线程跳过信号挂钩），
10 秒内必须退出——挂起即失败。
"""
import json
import socket
import sys
import threading
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import prod_server  # noqa: E402

EXIT_TIMEOUT_SEC = 10.0


class FakeConfigFS:
    """只读注入 config.json（listen 指向被占用的临时端口），其余路径视为不存在。"""

    def __init__(self, raw: bytes):
        self._raw = raw

    def exists(self, path):
        return False

    def read_bytes(self, path):
        return self._raw


def test_bind_conflict_second_instance_self_exits(monkeypatch):
    """端口被占时第二个实例干净自退：不挂起、不杀先绑者、快速 SystemExit。"""
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # 先绑者 = 本测试持有的监听 socket；端口由 OS 临时分配（不设 SO_REUSEADDR，
        # 保证第二个实例绑定必然冲突）。
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        port = holder.getsockname()[1]
        assert port not in prod_server._NEVER_BIND and port != 8900  # 绝不碰真实端口

        raw = json.dumps({
            "listen": "127.0.0.1:%d" % port,
            "api_key": "sk-bindfail-selftest-0000",
        }).encode()
        monkeypatch.setattr(prod_server, "ReadOnlyOsFS", lambda base="": FakeConfigFS(raw))
        monkeypatch.setenv("WB2A_PROD", "1")
        monkeypatch.setenv("WB2A_PROD_GO", "1")

        outcome = {}

        def _run():
            t0 = time.monotonic()
            try:
                prod_server.main()
                outcome["exc"] = None
            except BaseException as exc:  # noqa: BLE001 自退形态本身就是断言对象
                outcome["exc"] = exc
            finally:
                outcome["elapsed"] = time.monotonic() - t0

        th = threading.Thread(target=_run, name="prod-server-bind-fail", daemon=True)
        th.start()
        th.join(timeout=EXIT_TIMEOUT_SEC)
        assert not th.is_alive(), "bind 冲突后 %.0fs 内未退出（禁止挂起）" % EXIT_TIMEOUT_SEC

        exc = outcome["exc"]
        assert isinstance(exc, SystemExit), \
            "bind 冲突必须 SystemExit 干净自退（uvicorn STARTUP_FAILURE），实得 %r" % (exc,)
        assert exc.code, "bind 冲突退出码必须非 0，实得 %r" % (exc.code,)
        assert outcome["elapsed"] < EXIT_TIMEOUT_SEC, "自退耗时 %.1fs 超上限" % outcome["elapsed"]

        # 先绑者必须不受影响：仍在监听、仍可连接（不许杀先绑者）。
        assert holder.getsockname() == ("127.0.0.1", port)
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
    finally:
        holder.close()
