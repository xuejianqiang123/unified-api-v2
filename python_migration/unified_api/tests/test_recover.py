"""任务 #71：Python 手动恢复入口单测。

复用 watchdog 的探测/命令构造；subprocess 全部注入拦截，测试不拉真实进程、
不碰 8000/8900/8909、不写生产配置。
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import recover, watchdog  # noqa: E402

GO_BINARY = "unified-api-v2.exe"


class FakeSubprocess:
    """Records calls; no real process is ever spawned."""

    def __init__(self):
        self.calls = []

    def Popen(self, cmd, **kw):
        self.calls.append(("Popen", cmd, kw))
        return SimpleNamespace(pid=4242)

    def run(self, cmd, **kw):
        self.calls.append(("run", cmd, kw))
        return SimpleNamespace(stdout="", returncode=0)


def _probe(up=True, gw=True):
    """Injectable probe; records every port it is asked about."""
    calls = []

    def f(port):
        calls.append(port)
        if port == recover.PROVIDER_PORT:
            return up
        if port == watchdog.GW_PORT:
            return gw
        return False

    return f, calls


# ---------------------------------------------------------------- preflight / idempotency ----------------------------------------------------------------
def test_provider_down_refuses_and_does_not_touch_8900():
    fake = FakeSubprocess()
    probe, calls = _probe(up=False, gw=False)
    status = recover.recover(probe=probe, subprocess_mod=fake, log_fn=lambda m: None)
    assert status == "provider_down"
    assert calls == [8000]  # stops at preflight, never probes 8900
    assert fake.calls == []


def test_already_healthy_skips_launch():
    fake = FakeSubprocess()
    probe, calls = _probe(up=True, gw=True)
    status = recover.recover(probe=probe, subprocess_mod=fake, log_fn=lambda m: None)
    assert status == "already_healthy"
    assert calls == [8000, 8900]
    assert fake.calls == []


def test_idempotent_repeat_calls_never_spawn():
    probe, calls = _probe(up=True, gw=True)
    fake = FakeSubprocess()
    a = recover.recover(probe=probe, subprocess_mod=fake, log_fn=lambda m: None)
    b = recover.recover(probe=probe, subprocess_mod=fake, log_fn=lambda m: None)
    assert a == b == "already_healthy"
    assert fake.calls == []
    assert calls == [8000, 8900, 8000, 8900]


def test_probe_injected_port_order_never_checks_8909():
    probe, calls = _probe(up=True, gw=False)
    recover.recover(probe=probe, subprocess_mod=FakeSubprocess(), log_fn=lambda m: None)
    assert calls == [8000, 8900]
    assert 8909 not in calls


# ---------------------------------------------------------------- launch ----------------------------------------------------------------
def test_gap_launches_python_and_never_go():
    fake = FakeSubprocess()
    probe, _ = _probe(up=True, gw=False)
    status = recover.recover(probe=probe, subprocess_mod=fake, log_fn=lambda m: None)
    assert status == "recovered"
    assert [c[0] for c in fake.calls] == ["Popen"]
    cmd = fake.calls[0][1]
    assert cmd[:2] == ["cmd", "/c"]
    assert str(watchdog.STAGE4_LAUNCH) in cmd
    assert GO_BINARY not in " ".join(cmd)


def test_reuses_watchdog_helpers(monkeypatch):
    called = []
    orig = watchdog.gateway_command

    def spy():
        called.append(1)
        return orig()

    monkeypatch.setattr(watchdog, "gateway_command", spy)
    probe, _ = _probe(up=True, gw=False)
    recover.recover(probe=probe, subprocess_mod=FakeSubprocess(), log_fn=lambda m: None)
    assert len(called) >= 1  # launch command comes from watchdog, not reimplemented


# ---------------------------------------------------------------- dry-run ----------------------------------------------------------------
def test_dry_run_no_spawn_and_no_log(capsys):
    fake = FakeSubprocess()
    logs = []
    probe, _ = _probe(up=True, gw=False)
    status = recover.recover(dry_run=True, probe=probe,
                             subprocess_mod=fake, log_fn=logs.append)
    assert status == "dry_run"
    assert fake.calls == [] and logs == []
    out = capsys.readouterr().out
    assert "DRY-RUN" in out and str(watchdog.STAGE4_LAUNCH) in out
    assert GO_BINARY not in out


# ---------------------------------------------------------------- main / log ----------------------------------------------------------------
def test_main_provider_down_exit_code(monkeypatch, capsys):
    monkeypatch.setattr(recover, "recover", lambda **k: "provider_down")
    assert recover.main([]) == 2
    err = capsys.readouterr().err
    assert "ERROR" in err and "8000" in err


def test_main_healthy_exit_zero(monkeypatch):
    monkeypatch.setattr(recover, "recover", lambda **k: "already_healthy")
    assert recover.main([]) == 0


def test_log_is_ascii_only(monkeypatch, tmp_path):
    p = tmp_path / "r.log"
    monkeypatch.setattr(recover, "LOG_FILE", p)
    recover.log("recovered cmd=cafe\u00e9")
    data = p.read_bytes()
    data.decode("ascii")  # must not raise
    assert b"?" in data


def test_source_has_no_go_binary():
    src = Path(recover.__file__).read_text(encoding="utf-8")
    assert GO_BINARY not in src
