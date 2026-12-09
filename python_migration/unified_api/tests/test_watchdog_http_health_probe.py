"""A 判据（Validation-First，2026-12-09）：watchdog 区分「端口通但 HTTP 假死」。

背景（取证）：22:02 healthz / 面板全 5s 超时，但 TCP 8900 LISTENING，
watchdog `port_listening()` 纯 TCP → gw_listen=1 → decision=none → 不自愈。

判据契约（实现须按此签名落地）：
- `http_healthy(port, path=HTTP_HEALTH_PATH('/healthz/live'), timeout=3.0, *, fetch=None) -> bool`
  （T2 后默认路径改为纯 liveness；V1 只断言含 '/healthz' 子串，新旧路径兼容）
  fetch(url, timeout) -> int（HTTP 状态码）；抛异常一律 False；仅 200 为健康。
- `probe_ports(*, probe=None, http_fetch=None)` 返回键含 `gateway_http_ok`。
- `decide(..., gateway_http_ok=None)`：`gateway_listening and gateway_http_ok is False`
  且无 starting 守卫 → `restart_gateway_http_unhealthy` 动作；None 退化为旧端口逻辑。
- `http_strike(prev, *, healthy, threshold=2) -> (new_count, should_restart)` 纯函数。
- `execute` 处理 restart 动作时先 `taskkill /T /F` 杀旧树再 Popen（顺序可验）。
- `_verify_gateway_listening(..., http_probe=...)`：TCP 通但 HTTP 不健康 → False。
- `main(..., http_fetch=..., state_path=...)`：连续两次 HTTP 不健康才产重启动作。

全部通过依赖注入完成，零真实网络、零真实进程、零生产配置改动。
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


# ---------------------------------------------------------------- V1–V3 http_healthy 纯函数 ----------------------------------------------------------------
def test_v1_http_healthy_200_true_and_url_contains_healthz():
    calls = []

    def fetch(url, timeout):
        calls.append((url, timeout))
        return 200

    ok = watchdog.http_healthy(watchdog.GW_PORT, fetch=fetch)
    assert ok is True
    assert calls and "/healthz" in calls[0][0] and str(watchdog.GW_PORT) in calls[0][0]
    assert calls[0][1] > 0


@pytest.mark.parametrize("status", [204, 301, 401, 500, 503])
def test_v2_http_healthy_non_200_is_false(status):
    assert watchdog.http_healthy(watchdog.GW_PORT, fetch=lambda url, t: status) is False


def test_v3_http_healthy_fetch_exception_is_false():
    def fetch(url, timeout):
        raise TimeoutError("timed out")

    assert watchdog.http_healthy(watchdog.GW_PORT, fetch=fetch) is False


# ---------------------------------------------------------------- V4 probe_ports 新键 ----------------------------------------------------------------
def test_v4_probe_ports_exposes_gateway_http_ok():
    state = watchdog.probe_ports(
        probe=lambda p: p == watchdog.GW_PORT,
        http_fetch=lambda url, t: 503)
    assert state["gateway"] is True
    assert state["sidecar"] is False
    assert state["gateway_http_ok"] is False, "探针缺 gateway_http_ok 键：假死不可见"


# ---------------------------------------------------------------- V5–V7 decide 新动作与守卫 ----------------------------------------------------------------
def test_v5_decide_http_unhealthy_produces_restart_action():
    ds = watchdog.decide(True, True, gateway_http_ok=False)
    assert [d.action for d in ds] == ["restart_gateway_http_unhealthy"]
    assert "http" in ds[0].reason.lower()


def test_v6_decide_http_healthy_or_unknown_no_action():
    assert watchdog.decide(True, True, gateway_http_ok=True) == []
    assert watchdog.decide(True, True, gateway_http_ok=None) == [], \
        "None 必须退化为旧端口逻辑（向后兼容）"
    # 端口不通仍走原来的拉起动作，不新增 HTTP 重启
    assert [d.action for d in watchdog.decide(False, True, gateway_http_ok=False)] \
        == ["start_gateway_python"]


def test_v7_decide_grace_suppresses_http_restart():
    ds = watchdog.decide(True, True, gateway_http_ok=False, gateway_starting=True)
    assert ds == [], "grace 窗口内不得误杀启动中的网关"


# ---------------------------------------------------------------- V8 连续两次计数 ----------------------------------------------------------------
def test_v8_http_strike_two_consecutive_then_restart():
    assert watchdog.http_strike(0, healthy=True) == (0, False)
    assert watchdog.http_strike(1, healthy=True) == (0, False)
    assert watchdog.http_strike(0, healthy=False) == (1, False), "单次抖动不得重启"
    assert watchdog.http_strike(1, healthy=False) == (2, True), "连续两次才重启"
    assert watchdog.http_strike(5, healthy=False) == (6, True)


# ---------------------------------------------------------------- V9 execute reap→spawn 顺序 ----------------------------------------------------------------
def test_v9_restart_action_reaps_old_tree_before_spawn():
    fake = FakeSubprocess()
    stale = [watchdog.StaleCandidate(777, watchdog.GW_PORT)]
    watchdog.execute(
        [watchdog.Decision("restart_gateway_http_unhealthy", "http dead")],
        subprocess_mod=fake, log_fn=lambda m: None, verify=False,
        stale_candidates=stale,
        port_probe=lambda port: False)  # S6：reap 后端口已释放（本判据只验 reap→spawn 顺序）
    kinds = [c[0] for c in fake.calls]
    assert kinds == ["run", "Popen"], \
        "必须先 taskkill 旧树再 Popen，否则新进程 bind 8900 失败：%s" % kinds
    assert "taskkill" in fake.calls[0][1] and "/T" in fake.calls[0][1] \
        and "/F" in fake.calls[0][1] and "777" in fake.calls[0][1]
    assert "cmd" in fake.calls[1][1]


# ---------------------------------------------------------------- V10 verify 升级为 TCP+HTTP ----------------------------------------------------------------
def test_v10_verify_requires_http_not_only_tcp():
    logs = []
    ok = watchdog._verify_gateway_listening(
        lambda m: logs.append(m), timeout=0.01, interval=0.001,
        probe=lambda p: True, http_probe=lambda p: False)
    assert ok is False, "端口通但 HTTP 假死不得报 verified"
    assert any("nolisten" in m or "unhealthy" in m for m in logs), logs


def test_v10b_verify_passes_when_both_tcp_and_http_ok():
    ok = watchdog._verify_gateway_listening(
        lambda m: None, timeout=0.01, interval=0.001,
        probe=lambda p: True, http_probe=lambda p: True)
    assert ok is True


# ---------------------------------------------------------------- V11 main 连续两次不自愈 ----------------------------------------------------------------
def test_v11_main_two_strikes_then_decides_restart(tmp_path, monkeypatch, capsys):
    state_path = tmp_path / "http_strike.json"
    monkeypatch.setenv("WB2A_START_GRACE_SEC", "0")

    calls = []

    def run_once():
        calls.clear()
        rc = watchdog.main(
            ["--dry-run"], subprocess_mod=FakeSubprocess(),
            probe=lambda p: True,
            http_fetch=lambda url, t: 503,
            state_path=state_path)
        assert rc == 0
        out = capsys.readouterr().out
        return out

    first = run_once()
    assert "restart_gateway_http_unhealthy" not in first, \
        "首次 HTTP 失败不得重启：%s" % first
    assert "gw_http_ok=0" in first, first

    second = run_once()
    assert "restart_gateway_http_unhealthy" in second, \
        "连续两次 HTTP 失败必须触发自愈：%s" % second
