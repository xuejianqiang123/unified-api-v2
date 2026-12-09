"""T1 判据（Validation-First，2026-12-09）：HTTP 假死重启只 reap 持有 GW_PORT 的进程。

S1 根因（对抗式评审取证）：watchdog.py:481-485 收集 needle 匹配的全部 prod_server
进程，无端口归属过滤。同源多实例（8900 假死 + 8902 健康）会被一起 taskkill /T /F。

判据契约（实现须按此签名落地）：
- `watchdog.port_owner_pids(port, *, subprocess_mod=None) -> set[int]`：返回实际
  持有该端口的监听 PID；查询失败返回空集（fail-closed，不误杀）。
- `watchdog.main(..., port_owner=None)`：注入 `port_owner(port) -> set[int]`；
  restart_cands 只含 owner 集合内的 PID，owner 为空则一个都不 reap。

全部注入完成，零真实网络、零真实进程。
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import watchdog  # noqa: E402


class FakeSubprocess:
    def __init__(self, cim_stdout=""):
        self.calls = []
        self.cim_stdout = cim_stdout

    def run(self, cmd, **kw):
        self.calls.append(("run", list(cmd), kw))
        return SimpleNamespace(stdout=self.cim_stdout, stderr="", returncode=0)

    def Popen(self, cmd, **kw):
        self.calls.append(("Popen", list(cmd), kw))
        return SimpleNamespace(pid=4242)


# epoch=0 => age 极大；restart_cands 不按 age 过滤，只按端口 owner 过滤。
_CIM_TWO_INSTANCES = "1111|python.exe|0\n5555|python.exe|0\n"


def _run_main_twice(monkeypatch, tmp_path, capsys, *, cim_stdout=_CIM_TWO_INSTANCES,
                    owner_pids=()):
    fake = FakeSubprocess(cim_stdout)
    captured = {}
    real_execute = watchdog.execute

    def spy(decisions, **kw):
        captured["decisions"] = decisions
        captured["stale"] = list(kw.get("stale_candidates") or [])
        return real_execute(decisions, **kw)

    monkeypatch.setattr(watchdog, "execute", spy)
    monkeypatch.setenv("WB2A_START_GRACE_SEC", "0")
    state = tmp_path / "strike.json"
    for _ in range(2):  # 连续两次 HTTP 失败才产 restart 决策
        rc = watchdog.main(
            ["--dry-run"], subprocess_mod=fake, probe=lambda p: True,
            http_fetch=lambda url, t: 503, state_path=state,
            port_owner=lambda port: set(owner_pids))
        assert rc == 0
    return captured, capsys.readouterr().out


def test_t1a_port_owner_pids_interface_exists():
    assert callable(watchdog.port_owner_pids), \
        "缺 port_owner_pids：无法取得端口真实归属，S1 无法修复"


def test_t1b_main_reaps_only_gateway_port_owner(monkeypatch, tmp_path, capsys):
    """两个 prod_server 进程同时存在，只有 5555 持有 8900 → 只 reap 5555。"""
    captured, out = _run_main_twice(monkeypatch, tmp_path, capsys, owner_pids=(5555,))
    assert "restart_gateway_http_unhealthy" in out, \
        "两次 HTTP 失败必须触发 restart，判据前提不成立"
    assert [c.pid for c in captured["stale"]] == [5555], \
        "reap 候选必须只含持有 GW_PORT 的进程，实际=%s" \
        % [c.pid for c in captured["stale"]]
    assert all(c.port == watchdog.GW_PORT for c in captured["stale"])


def test_t1c_owner_lookup_failure_reaps_nothing(monkeypatch, tmp_path, capsys):
    """owner 查询失败（空集）→ fail-closed：一个都不杀，宁可不自愈也不误杀健康实例。"""
    captured, out = _run_main_twice(monkeypatch, tmp_path, capsys, owner_pids=())
    assert "restart_gateway_http_unhealthy" in out
    assert captured["stale"] == [], \
        "owner 查询失败时不得按 needle 全量 reap，实际=%s" \
        % [c.pid for c in captured["stale"]]


def test_t1d_owner_scoping_keeps_execute_reap_order(monkeypatch, tmp_path, capsys):
    """端口过滤后 reap→spawn 顺序不得退化（V9 语义在注入路径仍成立）。"""
    fake_calls = []
    real_execute = watchdog.execute

    def spy(decisions, **kw):
        stale = list(kw.get("stale_candidates") or [])
        result = real_execute(
            decisions, **{**kw, "subprocess_mod": FakeSubprocess(),
                          "verify": False, "dry_run": True})
        fake_calls.extend(stale)
        return result

    monkeypatch.setattr(watchdog, "execute", spy)
    monkeypatch.setenv("WB2A_START_GRACE_SEC", "0")
    state = tmp_path / "strike.json"
    for _ in range(2):
        watchdog.main(["--dry-run"], subprocess_mod=FakeSubprocess(),
                      probe=lambda p: True, http_fetch=lambda url, t: 503,
                      state_path=state, port_owner=lambda port: {5555})
    assert [c.pid for c in fake_calls] == [5555]
