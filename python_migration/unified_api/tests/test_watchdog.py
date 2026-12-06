"""任务 #70：纯 Python watchdog 单测。覆盖探测/决策/执行三段与 --dry-run。

所有 subprocess 均通过注入的 FakeSubprocess 拦截，测试绝不拉起任何真实进程、
不改端口、不写生产配置。
"""
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import watchdog  # noqa: E402

GO_BINARY = "unified-api-v2.exe"


class FakeSubprocess:
    """Records calls; no real process is ever spawned."""

    def __init__(self, cim_stdout=""):
        self.calls = []
        self.cim_stdout = cim_stdout

    def run(self, cmd, **kw):
        self.calls.append(("run", cmd, kw))
        return SimpleNamespace(stdout=self.cim_stdout, stderr="", returncode=0)

    def Popen(self, cmd, **kw):
        self.calls.append(("Popen", cmd, kw))
        return SimpleNamespace(pid=4242)


class RoutedSubprocess:
    """CIM fake: returns a 'PID|Name' line chosen by the queried process name."""

    def __init__(self, gw="", sc=""):
        self.gw = gw
        self.sc = sc
        self.calls = []

    def run(self, cmd, **kw):
        self.calls.append(("run", cmd, kw))
        ps = cmd[-1]
        out = self.gw if "python.exe" in ps else self.sc
        return SimpleNamespace(stdout=out, stderr="", returncode=0)


def cim_line(pid: int, name: str, age_sec: float) -> str:
    """One 'PID|Name|CreationDateEpoch' line, as the CIM query emits it."""
    return "%d|%s|%d\n" % (pid, name, time.time() - age_sec)


# ---------------------------------------------------------------- decide (pure) ----------------------------------------------------------------
def test_decide_gateway_healthy_no_action():
    ds = watchdog.decide(True, True)
    assert ds == []


def test_decide_gateway_down_starts_python_never_go():
    ds = watchdog.decide(False, True)
    assert [d.action for d in ds] == ["start_gateway_python"]
    blob = " ".join(d.action + " " + d.reason for d in ds)
    assert GO_BINARY not in blob
    assert "python" in blob.lower()


def test_decide_sidecar_healthy_no_action():
    ds = watchdog.decide(True, True)
    assert all("sidecar" not in d.action for d in ds)


def test_decide_sidecar_down_starts_sidecar():
    ds = watchdog.decide(True, False)
    assert [d.action for d in ds] == ["start_sidecar"]


def test_decide_both_down_two_independent_actions():
    ds = watchdog.decide(False, False)
    assert [d.action for d in ds] == ["start_gateway_python", "start_sidecar"]


def test_decide_gateway_starting_guard():
    ds = watchdog.decide(False, True, gateway_starting=True)
    assert ds == []


def test_decide_sidecar_starting_guard():
    ds = watchdog.decide(True, False, sidecar_starting=True)
    assert ds == []


def test_decide_is_pure_and_deterministic():
    a = watchdog.decide(False, False)
    b = watchdog.decide(False, False)
    assert a == b and all(isinstance(d, watchdog.Decision) for d in a)
    with pytest.raises(Exception):
        a[0].action = "mutated"  # frozen dataclass: decision is immutable


# ---------------------------------------------------------------- probe ----------------------------------------------------------------
def test_port_listening_true():
    class Conn:
        def close(self):
            pass

    assert watchdog.port_listening(8900, connector=lambda addr, t: Conn()) is True


def test_port_listening_false():
    def refuse(addr, t):
        raise ConnectionRefusedError("refused")

    assert watchdog.port_listening(8900, connector=refuse) is False


def test_probe_ports_injectable():
    state = watchdog.probe_ports(probe=lambda p: p == watchdog.GW_PORT)
    assert state == {"gateway": True, "sidecar": False}


# ---------------------------------------------------------------- execute ----------------------------------------------------------------
def test_execute_dry_run_no_spawn(capsys):
    fake = FakeSubprocess()
    ds = [watchdog.Decision("start_gateway_python", "r"),
          watchdog.Decision("start_sidecar", "r")]
    watchdog.execute(ds, dry_run=True, subprocess_mod=fake, log_fn=lambda m: None)
    assert fake.calls == []
    out = capsys.readouterr().out
    assert out.count("DRY-RUN") == 2


def test_execute_gateway_command_uses_stage4_launch_and_hidden():
    fake = FakeSubprocess()
    watchdog.execute([watchdog.Decision("start_gateway_python", "r")],
                     subprocess_mod=fake, log_fn=lambda m: None)
    assert [c[0] for c in fake.calls] == ["Popen"]
    _, cmd, kw = fake.calls[0]
    assert cmd[:2] == ["cmd", "/c"]
    assert str(watchdog.STAGE4_LAUNCH) in cmd
    assert GO_BINARY not in " ".join(cmd)
    if os.name == "nt":
        assert kw["creationflags"] & 0x08000000  # CREATE_NO_WINDOW
        assert kw["creationflags"] & 0x00000008  # DETACHED_PROCESS (blocking launcher)


def test_execute_sidecar_command_uses_powershell_ps1():
    fake = FakeSubprocess()
    watchdog.execute([watchdog.Decision("start_sidecar", "r")],
                     subprocess_mod=fake, log_fn=lambda m: None)
    assert [c[0] for c in fake.calls] == ["run"]
    _, cmd, kw = fake.calls[0]
    assert cmd[:5] == ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
    assert str(watchdog.SIDECAR_PS1) in cmd
    assert GO_BINARY not in " ".join(cmd)
    if os.name == "nt":
        assert kw["creationflags"] & 0x08000000  # CREATE_NO_WINDOW


def test_execute_never_emits_go_binary_in_commands():
    fake = FakeSubprocess()
    ds = watchdog.decide(False, False)
    watchdog.execute(ds, subprocess_mod=fake, log_fn=lambda m: None)
    blob = " ".join(str(x) for c in fake.calls for x in (c[1], c[2]))
    assert GO_BINARY not in blob
    assert len(fake.calls) == 2


# ---------------------------------------------------------------- process guard ----------------------------------------------------------------
def test_detect_starting_uses_cim():
    if os.name != "nt":
        pytest.skip("CIM guard is Windows-only by design")
    fake = RoutedSubprocess(gw=cim_line(4242, "python.exe", 5),
                            sc=cim_line(9001, "node.exe", 5))
    state = watchdog.detect_starting(subprocess_mod=fake)
    assert state == {"gateway": 1, "sidecar": 1}
    assert len(fake.calls) == 2
    assert "Get-CimInstance" in fake.calls[0][1][-1]


def test_cim_query_filters_by_process_name_and_excludes_self():
    if os.name != "nt":
        pytest.skip("CIM guard is Windows-only by design")
    fake = RoutedSubprocess()
    watchdog.detect_starting(subprocess_mod=fake)
    gw_ps = fake.calls[0][1][-1]
    sc_ps = fake.calls[1][1][-1]
    assert "Name='python.exe'" in gw_ps and "Name='pythonw.exe'" in gw_ps
    assert "Name='node.exe'" in sc_ps
    assert "$_.ProcessId -ne $PID" in gw_ps
    assert "$_.ProcessId -ne $PID" in sc_ps
    assert "-like '*python_migration.unified_api.prod_server*'" in gw_ps
    assert "-like '*server.js*'" in sc_ps


def test_powershell_self_match_must_not_suppress_recovery():
    """P0 regression: the querying powershell.exe carries the needle in its own
    -Command line. It must never be mistaken for a starting process."""
    fake = RoutedSubprocess(gw=cim_line(1234, "powershell.exe", 5),
                            sc=cim_line(1235, "powershell.exe", 5))
    state = watchdog.detect_starting(subprocess_mod=fake)
    assert state == {"gateway": 0, "sidecar": 0}
    decisions = watchdog.decide(gateway_listening=False, sidecar_listening=False,
                                gateway_starting=state["gateway"],
                                sidecar_starting=state["sidecar"])
    assert "start_gateway_python" in [d.action for d in decisions]
    assert "start_sidecar" in [d.action for d in decisions]


def test_sidecar_self_match_alone_still_launches_sidecar():
    """Gateway may genuinely be starting while the sidecar guard self-matches."""
    fake = RoutedSubprocess(gw=cim_line(4242, "python.exe", 5),
                            sc=cim_line(1235, "powershell.exe", 5))
    state = watchdog.detect_starting(subprocess_mod=fake)
    assert state == {"gateway": 1, "sidecar": 0}
    decisions = watchdog.decide(gateway_listening=True, sidecar_listening=False,
                                gateway_starting=state["gateway"],
                                sidecar_starting=state["sidecar"])
    assert [d.action for d in decisions] == ["start_sidecar"]


def test_detect_starting_best_effort_on_error():
    class Boom:
        def run(self, *a, **k):
            raise OSError("no powershell")

    assert watchdog.detect_starting(subprocess_mod=Boom()) == {
        "gateway": 0, "sidecar": 0,
    }


# ------------------------------------------------------------- age gate (O2) -------------------------------------------------------------
def test_fresh_candidate_within_grace_suppresses_start():
    """A gateway genuinely starting (age < grace) holds off recovery."""
    fake = RoutedSubprocess(gw=cim_line(4242, "python.exe", 5), sc="")
    state = watchdog.detect_starting(subprocess_mod=fake, grace_sec=180)
    assert state == {"gateway": 1, "sidecar": 0}
    ds = watchdog.decide(False, True, gateway_starting=bool(state["gateway"]),
                         sidecar_starting=bool(state["sidecar"]))
    assert ds == []  # decision=none: fresh candidate suppresses


def test_stale_leftover_beyond_grace_must_not_suppress():
    """O2 fix: a stale residue process (age > grace) must NOT suppress
    start_gateway_python -- the 8900 gap still gets healed."""
    fake = RoutedSubprocess(gw=cim_line(4242, "python.exe", 600), sc="")
    state = watchdog.detect_starting(subprocess_mod=fake, grace_sec=180)
    assert state == {"gateway": 0, "sidecar": 0}
    ds = watchdog.decide(False, True, gateway_starting=bool(state["gateway"]),
                         sidecar_starting=bool(state["sidecar"]))
    assert [d.action for d in ds] == ["start_gateway_python"]


def test_no_candidate_gap_starts():
    """Empty window: no candidate at all -> the gap produces the start."""
    fake = RoutedSubprocess(gw="", sc="")
    state = watchdog.detect_starting(subprocess_mod=fake, grace_sec=180)
    assert state == {"gateway": 0, "sidecar": 0}
    ds = watchdog.decide(False, True, gateway_starting=bool(state["gateway"]),
                         sidecar_starting=bool(state["sidecar"]))
    assert [d.action for d in ds] == ["start_gateway_python"]


def test_wb2a_start_grace_sec_env_override(monkeypatch):
    """WB2A_START_GRACE_SEC overrides the 180s default in both directions."""
    monkeypatch.delenv(watchdog.GRACE_ENV, raising=False)
    assert watchdog.start_grace_sec() == 180.0
    fake = RoutedSubprocess(gw=cim_line(4242, "python.exe", 45), sc="")
    monkeypatch.setenv(watchdog.GRACE_ENV, "30")
    assert watchdog.detect_starting(subprocess_mod=fake) == {"gateway": 0, "sidecar": 0}
    monkeypatch.setenv(watchdog.GRACE_ENV, "600")
    assert watchdog.detect_starting(subprocess_mod=fake) == {"gateway": 1, "sidecar": 0}


def test_stale_leftover_does_not_hide_fresh_candidate():
    """Stale residue plus a fresh starter: the fresh one still guards."""
    fake = RoutedSubprocess(
        gw=cim_line(1, "python.exe", 600) + cim_line(2, "python.exe", 3), sc="")
    state = watchdog.detect_starting(subprocess_mod=fake, grace_sec=180)
    assert state == {"gateway": 1, "sidecar": 0}


def test_malformed_candidate_never_suppresses():
    """Unparseable probe output fails open toward recovery (no false guard):
    wrong field count, garbage lines, and a 3-field line with an
    unparseable epoch are all dropped, never counted as starting."""
    fake = RoutedSubprocess(
        gw="4242|python.exe\nnot-a-cim-line\n7777|python.exe|garbage\n", sc="")
    state = watchdog.detect_starting(subprocess_mod=fake, grace_sec=180)
    assert state == {"gateway": 0, "sidecar": 0}


def test_grace_env_invalid_fails_loud(monkeypatch):
    """Config format errors surface at load time, never get reinterpreted."""
    for bad in ("soon", "-1", "nan"):
        monkeypatch.setenv(watchdog.GRACE_ENV, bad)
        with pytest.raises(ValueError) as ei:
            watchdog.start_grace_sec()
        assert watchdog.GRACE_ENV in str(ei.value)


# ---------------------------------------------------------------- log / module ----------------------------------------------------------------
def test_log_is_ascii_only(monkeypatch, tmp_path):
    p = tmp_path / "wl.log"
    monkeypatch.setattr(watchdog, "LOG_FILE", p)
    watchdog.log("gateway ok cmd=cafe\u00e9")
    data = p.read_bytes()
    data.decode("ascii")  # must not raise
    assert b"?" in data  # non-ASCII replaced


def test_module_source_never_mentions_go_binary():
    src = Path(watchdog.__file__).read_text(encoding="utf-8")
    assert GO_BINARY not in src


def test_main_dry_run_no_spawn(monkeypatch, capsys, tmp_path):
    calls = []
    monkeypatch.setattr(watchdog, "LOG_FILE", tmp_path / "wl.log")
    monkeypatch.setattr(watchdog, "probe_ports",
                        lambda **k: {"gateway": False, "sidecar": True})
    monkeypatch.setattr(watchdog, "detect_starting",
                        lambda **k: {"gateway": False, "sidecar": False})
    monkeypatch.setattr(watchdog, "execute", lambda ds, **kw: calls.append((ds, kw)))
    rc = watchdog.main(["--dry-run"], subprocess_mod=FakeSubprocess())
    assert rc == 0
    assert calls[0][1]["dry_run"] is True
    assert [d.action for d in calls[0][0]] == ["start_gateway_python"]
    out = capsys.readouterr().out
    assert "dry_run=1" in out and "gw_listen=0" in out


# ---------------------------------------------------------------- observability ----------------------------------------------------------------
def test_main_logs_probe_starting_decision(monkeypatch, tmp_path):
    """Every run writes one structured line: probe port state, starting
    candidate counts and the decision -- decision=none included."""
    p = tmp_path / "wl.log"
    monkeypatch.setattr(watchdog, "LOG_FILE", p)
    monkeypatch.setattr(watchdog, "probe_ports",
                        lambda **k: {"gateway": True, "sidecar": False})
    monkeypatch.setattr(watchdog, "detect_starting",
                        lambda **k: {"gateway": 0, "sidecar": 1})
    monkeypatch.setattr(watchdog, "execute", lambda ds, **kw: None)
    # Injected subprocess: the stale-candidate probe must never spawn a real
    # powershell.exe from a unit test (and must never reap anything real).
    watchdog.main([], subprocess_mod=FakeSubprocess())
    watchdog.main(["--dry-run"], subprocess_mod=FakeSubprocess())
    lines = p.read_text(encoding="ascii").splitlines()
    assert len(lines) == 2
    assert "gw_listen=1 sc_listen=0 gw_starting=0 sc_starting=1 decision=none dry_run=0" in lines[0]
    assert "decision=none dry_run=1" in lines[1]


def test_main_logs_decision_actions(monkeypatch, tmp_path):
    p = tmp_path / "wl.log"
    monkeypatch.setattr(watchdog, "LOG_FILE", p)
    monkeypatch.setattr(watchdog, "probe_ports",
                        lambda **k: {"gateway": False, "sidecar": False})
    monkeypatch.setattr(watchdog, "detect_starting",
                        lambda **k: {"gateway": 0, "sidecar": 0})
    monkeypatch.setattr(watchdog, "execute", lambda ds, **kw: None)
    watchdog.main([], subprocess_mod=FakeSubprocess())
    assert "decision=start_gateway_python,start_sidecar" in p.read_text(encoding="ascii")


def test_stage4_launch_banner_appends_startup_timestamp():
    """The launcher must append a timestamped banner to the out log so a
    0-byte redirect log can no longer mask a dead or alive prod_server."""
    src = watchdog.STAGE4_LAUNCH.read_text(encoding="utf-8", errors="replace").lower()
    lines = src.splitlines()
    banners = [i for i, ln in enumerate(lines)
               if ln.strip().startswith("echo") and "stage4_prod_server.out.log" in ln]
    starts = [i for i, ln in enumerate(lines) if "prod_server" in ln and "python" in ln]
    assert banners and starts
    assert banners[0] < starts[0]  # banner comes before the server start line
    assert "%date%" in lines[banners[0]] and "%time%" in lines[banners[0]]
