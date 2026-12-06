"""watchdog 僵尸回收 + 启动后校验判据（2026-12-05 8900 假自愈事故整改）。

事故链：进程挂死（端口掉监听但进程树存活、持有 out.log append 句柄）
→ watchdog 每分钟 Popen 报 ok（仅创建成功）→ 新实例 echo 重定向撞锁被
cmd.exe 中止 → python 行从未执行 → 服务永远起不来。
判据：① 超龄且不监听的候选是僵尸，必须整树回收（taskkill /T）；
② 启动后必须校验端口，日志不得把「已派发」写成「ok」。
所有 subprocess 经 FakeSubprocess 拦截，绝不拉起真实进程。
"""
import sys
import time
from pathlib import Path
from types import SimpleNamespace

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import watchdog  # noqa: E402


class FakeSubprocess:
    """Records calls; no real process is ever spawned."""

    def __init__(self):
        self.calls = []

    def run(self, cmd, **kw):
        self.calls.append(("run", [str(c) for c in cmd], kw))
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    def Popen(self, cmd, **kw):
        self.calls.append(("Popen", [str(c) for c in cmd], kw))
        return SimpleNamespace(pid=4242)


class CimSubprocess(FakeSubprocess):
    """Routes the CIM query by process name in the powershell command text."""

    def __init__(self, gw="", sc=""):
        super().__init__()
        self.gw = gw
        self.sc = sc

    def run(self, cmd, **kw):
        self.calls.append(("run", [str(c) for c in cmd], kw))
        ps = str(cmd[-1])
        out = self.gw if "python.exe" in ps else self.sc
        return SimpleNamespace(stdout=out, stderr="", returncode=0)


def cim_line(pid: int, name: str, age_sec: float) -> str:
    return "%d|%s|%d\n" % (pid, name, time.time() - age_sec)


# ---------------------------------------------------------------- stale detection ----------------------------------------------------------------
def test_stale_candidate_is_old_and_not_listening():
    sp = CimSubprocess(gw=cim_line(31296, "python.exe", age_sec=500))
    out = watchdog.stale_candidates(
        port_open=False, grace_sec=100.0, subprocess_mod=sp)
    assert [c.pid for c in out] == [31296]
    assert out[0].port == watchdog.GW_PORT


def test_fresh_candidate_is_never_stale():
    sp = CimSubprocess(gw=cim_line(5000, "python.exe", age_sec=30))
    assert watchdog.stale_candidates(
        port_open=False, grace_sec=100.0, subprocess_mod=sp) == []


def test_old_candidate_but_port_listening_is_not_stale():
    """Old age alone is not enough: a healthy long-running gateway (11:37 ->
    16:03) must never be reaped just for being old."""
    sp = CimSubprocess(gw=cim_line(31296, "python.exe", age_sec=500))
    assert watchdog.stale_candidates(
        port_open=True, grace_sec=100.0, subprocess_mod=sp) == []


def test_stale_ignores_wrong_process_name():
    """A powershell.exe carrying the needle in its own command line is never
    a gateway zombie (self-match P0, same gate as detect_starting)."""
    sp = CimSubprocess(gw=cim_line(777, "powershell.exe", age_sec=500))
    assert watchdog.stale_candidates(
        port_open=False, grace_sec=100.0, subprocess_mod=sp) == []


# ---------------------------------------------------------------- reap ----------------------------------------------------------------
def test_reap_kills_whole_tree_with_taskkill():
    sp = FakeSubprocess()
    logs = []
    watchdog.reap_stale([watchdog.StaleCandidate(31296, watchdog.GW_PORT)],
                        subprocess_mod=sp, log_fn=logs.append)
    kills = [c for c in sp.calls if c[0] == "run" and "taskkill" in " ".join(c[1])]
    assert len(kills) == 1
    joined = " ".join(kills[0][1]).lower()
    assert "/t" in joined and "/f" in joined and "/pid" in joined
    assert "31296" in joined
    assert any("31296" in line for line in logs)


def test_reap_noop_on_empty_list():
    sp = FakeSubprocess()
    watchdog.reap_stale([], subprocess_mod=sp, log_fn=lambda m: None)
    assert sp.calls == []


# ---------------------------------------------------------------- launch verification ----------------------------------------------------------------
def test_execute_logs_spawned_then_nolisten_not_ok(monkeypatch):
    """P001 反制：Popen 创建成功 ≠ 服务起来了。端口始终不监听时，
    日志必须出现 spawned（已派发）与 nolisten（未监听），
    绝不允许出现把派发当成功的 ' ok '。"""
    sp = FakeSubprocess()
    logs = []
    monkeypatch.setattr(watchdog, "port_listening",
                        lambda *a, **k: False)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    watchdog.execute(
        [watchdog.Decision("start_gateway_python", "test")],
        subprocess_mod=sp, log_fn=logs.append,
        verify=True, verify_timeout=0.5, verify_interval=0.1)
    joined = "\n".join(logs)
    assert "spawned" in joined
    assert "nolisten" in joined
    assert " ok " not in joined


def test_execute_logs_verified_when_port_listens(monkeypatch):
    sp = FakeSubprocess()
    logs = []
    monkeypatch.setattr(watchdog, "port_listening",
                        lambda *a, **k: True)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    watchdog.execute(
        [watchdog.Decision("start_gateway_python", "test")],
        subprocess_mod=sp, log_fn=logs.append,
        verify=True, verify_timeout=0.5, verify_interval=0.1)
    assert any("verified" in line for line in logs)


def test_execute_verify_off_keeps_legacy_behaviour(monkeypatch):
    sp = FakeSubprocess()
    logs = []
    monkeypatch.setattr(time, "sleep", lambda s: None)
    watchdog.execute(
        [watchdog.Decision("start_gateway_python", "test")],
        subprocess_mod=sp, log_fn=logs.append, verify=False)
    assert any("spawned" in line for line in logs)
