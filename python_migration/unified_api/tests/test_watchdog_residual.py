"""残余中低危判据（Validation-First，2026-12-10）：S4/S5/S6 + T4。

S4 strike read-modify-write 非原子：计划任务与手动触发重叠可双杀双起。
S5 grace 期抑制 restart 但 strike 照常累加：grace 一过立即重启，无重新观察窗口。
S6 reap 后未等端口释放即 spawn：verify 可能探到未死透的旧进程 → 假绿。
T4 V11 仅 --dry-run 字符串：无端到端闭环判据。

判据契约（实现须按此签名落地）：
- `advance_http_strike(path, *, healthy, threshold=2, load_fn=None, save_fn=None,
  lock_fn=None) -> (count, should_restart)`：读-改-写全程持锁；注入的 load/save
  可制造交错窗口，锁必须覆盖整个 RMW。
- `main(..., starting=None)`：注入 `{'gateway': int}` 覆盖 detect_starting；
  gateway_starting=True 时 strike 不得累加（不写盘），grace 过后重新观察。
- `execute(..., port_probe=None, port_wait_timeout=..., sleep_fn=None)`：reap 后
  轮询 GW_PORT 直到释放才 Popen；超时未释放则不 spawn。
- 全部注入完成，零真实网络/进程/端口。
"""
import sys
import threading
import time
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
        self.calls.append(("run", list(cmd)))
        return SimpleNamespace(stdout=self.cim_stdout, stderr="", returncode=0)

    def Popen(self, cmd, **kw):
        self.calls.append(("Popen", list(cmd)))
        return SimpleNamespace(pid=4242)


# ---------------------------------------------------------------- S4 strike 原子 ----------------------------------------------------------------
def test_s4a_advance_http_strike_interface_exists():
    assert callable(watchdog.advance_http_strike), \
        "缺 advance_http_strike：strike RMW 无法原子化"


def test_s4b_concurrent_failures_no_lost_update(tmp_path):
    """20 线程并发失败 + 注入慢 load/save 制造交错窗口；无锁会丢更新（count<20）。"""
    path = tmp_path / "strike.json"

    class SlowIO:
        def load(self, p):
            time.sleep(0.008)
            return watchdog._load_http_strike(p)

        def save(self, p, count):
            time.sleep(0.008)
            watchdog._save_http_strike(p, count)

    io = SlowIO()
    errors = []
    shared_lock = threading.Lock()  # 单一锁实例；每次新建会失去互斥（判据假红）

    def worker():
        try:
            watchdog.advance_http_strike(
                path, healthy=False, threshold=999,
                load_fn=io.load, save_fn=io.save,
                lock_fn=lambda _path: shared_lock)
        except Exception as exc:  # noqa: BLE001 判据内如实记录
            errors.append(repr(exc))

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors, errors[:3]
    final = watchdog._load_http_strike(path)
    assert final == 20, \
        "并发失败丢更新：期望 count=20，实际=%d（strike RMW 非原子）" % final


def test_s4c_healthy_resets_count(tmp_path):
    path = tmp_path / "strike.json"
    watchdog._save_http_strike(path, 5)
    count, restart = watchdog.advance_http_strike(path, healthy=True, threshold=2)
    assert (count, restart) == (0, False)
    assert watchdog._load_http_strike(path) == 0


# ---------------------------------------------------------------- S5 grace 期 strike ----------------------------------------------------------------
def test_s5a_main_accepts_starting_injection(tmp_path, monkeypatch):
    monkeypatch.setenv("WB2A_START_GRACE_SEC", "0")
    state = tmp_path / "strike.json"
    for _ in range(2):
        rc = watchdog.main(
            ["--dry-run"], subprocess_mod=FakeSubprocess(), probe=lambda p: True,
            http_fetch=lambda url, t: 503, state_path=state,
            port_owner=lambda port: set(), starting={"gateway": 1, "sidecar": 0})
        assert rc == 0
    assert watchdog._load_http_strike(state) == 0, \
        "grace 期（starting>0）不得累加 strike，否则 grace 一过立即重启"
    assert watchdog.HTTP_STRIKE_THRESHOLD >= 2


def test_s5b_main_counts_when_not_starting(tmp_path, monkeypatch):
    monkeypatch.setenv("WB2A_START_GRACE_SEC", "0")
    state = tmp_path / "strike.json"
    for _ in range(2):
        watchdog.main(
            ["--dry-run"], subprocess_mod=FakeSubprocess(), probe=lambda p: True,
            http_fetch=lambda url, t: 503, state_path=state,
            port_owner=lambda port: set(), starting={"gateway": 0, "sidecar": 0})
    assert watchdog._load_http_strike(state) == 2, \
        "非 grace 期连续两次失败必须累计到 2"


# ---------------------------------------------------------------- S6 reap 后等端口释放 ----------------------------------------------------------------
def test_s6a_reap_waits_port_release_before_spawn():
    states = iter([True, True, False])
    seen = []

    def probe(port):
        v = next(states, False)
        seen.append(("probe", port, v))
        return v

    fake = FakeSubprocess()
    watchdog.execute(
        [watchdog.Decision("restart_gateway_http_unhealthy", "http dead")],
        subprocess_mod=fake, log_fn=lambda m: None, verify=False,
        stale_candidates=[watchdog.StaleCandidate(777, watchdog.GW_PORT)],
        port_probe=probe, port_wait_timeout=5.0, sleep_fn=lambda s: None)
    kinds = [c[0] for c in fake.calls]
    probe_count = sum(1 for c in seen if c[0] == "probe")
    assert probe_count >= 3, "reap 后必须轮询端口直到释放，probe 次数=%d" % probe_count
    assert seen[-1][2] is False, "必须在探到端口释放后才 spawn"
    assert kinds == ["run", "Popen"], kinds


def test_s6b_port_never_releases_skips_spawn():
    fake = FakeSubprocess()
    watchdog.execute(
        [watchdog.Decision("restart_gateway_http_unhealthy", "http dead")],
        subprocess_mod=fake, log_fn=lambda m: None, verify=False,
        stale_candidates=[watchdog.StaleCandidate(777, watchdog.GW_PORT)],
        port_probe=lambda port: True, port_wait_timeout=0.05,
        sleep_fn=lambda s: None)
    kinds = [c[0] for c in fake.calls]
    assert "Popen" not in kinds, \
        "端口未释放仍 spawn 会 bind 失败且 verify 假绿；实际=%s" % kinds


# ---------------------------------------------------------------- T4 端到端闭环 ----------------------------------------------------------------
def test_t4_main_live_spawns_only_on_second_strike(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("WB2A_START_GRACE_SEC", "0")
    state = tmp_path / "strike.json"
    fake = FakeSubprocess()

    def once():
        fake.calls.clear()
        capsys.readouterr()
        rc = watchdog.main(
            [], subprocess_mod=fake, probe=lambda p: True,
            http_fetch=lambda url, t: 503, state_path=state,
            port_owner=lambda port: set(), starting={"gateway": 0, "sidecar": 0},
            port_probe=lambda port: False)  # reap 后端口已释放（T4 只验 strike→spawn 闭环）
        assert rc == 0
        return list(fake.calls)

    first = once()
    assert not any(c[0] == "Popen" for c in first), "首次失败不得真 spawn"
    second = once()
    assert any(c[0] == "Popen" for c in second), \
        "连续两次 HTTP 失败必须真 spawn（非 dry-run 闭环）"
    kinds = [c[0] for c in second]
    assert "run" not in kinds or kinds.index("run") < kinds.index("Popen")
