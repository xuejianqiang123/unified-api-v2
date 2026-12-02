"""L1 P1 排程内核单测：resolve/不可变 Spec、NextCheckinAt、nextWake、防重入三层、
迟到宽限、可中断主循环，以及 Spec §5 静态红线（零三方依赖 / import 单向 / 不新增开关）。
"""
from __future__ import annotations

import ast
import random
import sys
import threading
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import config  # noqa: E402
from python_migration.unified_api.scheduler import (  # noqa: E402
    BusyError, ScheduleSpec, Scheduler, resolve,
)
from python_migration.unified_api.scheduler import jitter  # noqa: E402

UTC = timezone.utc
CST = timezone(timedelta(hours=8))
PKG = Path(__file__).resolve().parents[1] / "scheduler"


def test_resolve_defaults_and_frozen_spec():
    spec = resolve()
    assert spec.enabled == {k: True for k in jitter.KINDS}
    assert spec.hours == {
        "checkin": (9, 21), "travel": (9, 21), "activity": (10,),
        "keepalive": (22,), "school": (12,), "cat": (1,),
    }
    assert spec.activity_report_count == 5 and spec.retry_max_per_day == 1
    assert spec.random_delay_seed == ""  # 实例盐，非 config 键
    try:
        spec.jitter_minutes = 5
    except FrozenInstanceError:
        pass
    else:
        raise AssertionError("ScheduleSpec must be immutable")


def test_resolve_normalizes_copy_without_mutating_source():
    raw = config.Schedule()
    spec = resolve(raw)
    assert spec.hours["checkin"] == (9, 21) and raw.checkin_hours is None
    assert spec.activity_report_count == 1  # <=0 归一


def test_construction_has_no_side_effects_and_starts_no_thread():
    before = threading.active_count()
    scheduler = Scheduler()
    assert threading.active_count() == before
    assert not scheduler.stop_event.is_set()
    assert scheduler._handlers == {}


def test_next_checkin_at_matches_go_next_fire_and_disabled_returns_none():
    spec = replace(resolve(), jitter_minutes=30, jitter_salt="depot-A")
    scheduler = Scheduler(spec)
    now = datetime(2026, 12, 3, 21, 0, tzinfo=UTC)
    assert scheduler.next_checkin_at(now) == datetime(2026, 12, 3, 21, 26, 37, tzinfo=UTC)
    disabled = replace(spec, enabled={**spec.enabled, "checkin": False})
    assert Scheduler(disabled).next_checkin_at(now) is None


class FakeLedger:
    def __init__(self, armed=None, consume=False):
        self.armed = armed or {}
        self.consume = consume
        self.consumed = []

    def ArmedRetries(self, now):
        return self.armed

    def ConsumeRetry(self, kind, now):
        if self.consume:
            self.consumed.append((kind, now))
            return True
        return False


def test_next_wake_same_hour_multi_kind_and_disabled_skip():
    spec = replace(resolve(), jitter_minutes=0, jitter_salt="")
    now = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)
    at, kinds = Scheduler(spec).next_wake(now)
    assert at == datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    assert kinds == ["checkin", "travel"]  # 同刻多类，按 KINDS 固定序
    reduced = replace(spec, enabled={**spec.enabled, "travel": False})
    assert Scheduler(reduced).next_wake(now)[1] == ["checkin"]


def test_next_wake_armed_retries_compete_and_dedupe():
    spec = replace(resolve(), jitter_minutes=0)
    now = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)
    ledger = FakeLedger(armed={"checkin": datetime(2026, 12, 3, 7, 30, tzinfo=UTC),
                               "cat": datetime(2026, 12, 4, 1, tzinfo=UTC)})
    at, kinds = Scheduler(spec, ledger=ledger).next_wake(now)
    assert at == datetime(2026, 12, 3, 7, 30, tzinfo=UTC)  # 已过点的重试立即补跑
    assert "checkin" in kinds and kinds.count("checkin") == 1
    same = FakeLedger(armed={"checkin": datetime(2026, 12, 3, 9, 0, tzinfo=UTC)})
    assert Scheduler(spec, ledger=same).next_wake(now)[1] == ["checkin", "travel"]


def test_all_disabled_next_wake_is_empty():
    spec = replace(resolve(), enabled={k: False for k in jitter.KINDS})
    assert Scheduler(spec).next_wake(datetime(2026, 12, 3, 8, tzinfo=UTC)) == (None, [])


def test_task_mutex_trylock_fails_fast_and_releases():
    scheduler = Scheduler()
    with scheduler.locked("checkin"):
        try:
            with scheduler.locked("checkin"):
                raise AssertionError("TryLock must fail")
        except BusyError as exc:
            assert exc.kind == "checkin"
    with scheduler.locked("checkin"):
        pass  # 已归还


def test_manual_double_click_and_scheduled_collision():
    seen = []

    def handler(kind, trigger, scheduler, now):
        seen.append(trigger)
        if len(seen) == 1:
            try:
                scheduler.run_manual(kind)  # 同任务连点
            except BusyError:
                seen.append("busy")

    scheduler = Scheduler(handlers={"checkin": handler})
    scheduler.run_manual("checkin")
    assert seen == ["manual", "busy"]
    assert "checkin" not in scheduler._running  # finally 清理
    with scheduler.locked("checkin"):
        try:
            scheduler.run_manual("checkin")
        except BusyError:
            pass
        else:
            raise AssertionError("manual vs scheduled must collide")
    assert seen == ["manual", "busy"]  # 撞车时 handler 不执行


def test_dispatch_retry_consumption_only_on_scheduled():
    seen = []
    ledger = FakeLedger(consume=True)
    scheduler = Scheduler(ledger=ledger,
                          handlers={"checkin": lambda **kw: seen.append(kw["trigger"])})
    scheduler.dispatch("checkin", trigger="scheduled")
    scheduler.dispatch("checkin", trigger="manual")
    assert seen == ["retry", "manual"]
    assert len(ledger.consumed) == 1


def test_daily_claim_marks_are_cst_and_idempotent():
    scheduler = Scheduler()
    late_utc = datetime(2026, 12, 3, 15, 30, tzinfo=UTC)  # = 12-03 23:30 CST
    next_utc = datetime(2026, 12, 3, 16, 30, tzinfo=UTC)  # = 12-04 00:30 CST
    assert scheduler.claim_day("adoptTried", "u1", late_utc) is True
    assert scheduler.claim_day("adoptTried", "u1", late_utc) is False
    assert scheduler.claim_day("adoptTried", "u1", next_utc) is True
    assert scheduler.claimed_today("rewardClaimed", "u1", late_utc) is False


def test_account_gap_only_on_scheduled_batch_with_legal_bounds():
    spec = replace(resolve(), account_delay_min_seconds=2, account_delay_max_seconds=5)
    scheduler = Scheduler(spec)
    assert scheduler.account_gap(800, scheduled=False) == 800
    rng = random.Random(42)
    for _ in range(20):
        assert 802 <= scheduler.account_gap(800, scheduled=True, rng=rng) <= 805
    bad = replace(spec, account_delay_min_seconds=7, account_delay_max_seconds=5)
    assert Scheduler(bad).account_gap(800, scheduled=True) == 800
    seen = []
    scheduler._handlers["checkin"] = lambda **kw: seen.append(scheduler.account_gap(800))
    scheduler.run_batch(["checkin"])
    assert 802 <= seen[0] <= 805


def test_await_grace_on_time_zero_delay_late_waits_five_seconds():
    scheduler = Scheduler()
    planned = datetime(2026, 12, 3, 9, tzinfo=UTC)
    sleep_calls = []
    scheduler._sleep = lambda seconds: sleep_calls.append(seconds) or False
    assert scheduler.await_grace(planned, planned + timedelta(milliseconds=500)) is True
    assert sleep_calls == []
    assert scheduler.await_grace(planned, planned + timedelta(seconds=2)) is True
    assert sleep_calls == [5.0]
    scheduler._sleep = lambda seconds: True
    assert scheduler.await_grace(planned, planned + timedelta(seconds=2)) is False


class FakeEvent:
    def __init__(self, results):
        self.results = list(results)
        self._set = False

    def wait(self, timeout=None):
        return self.results.pop(0) if self.results else self._set

    def is_set(self):
        return self._set

    def set(self):
        self._set = True


def test_run_loop_dispatches_once_then_stops_on_cancel():
    seen = []
    scheduler = Scheduler(handlers={"checkin": lambda **kw: seen.append(kw["trigger"])})
    scheduler.stop_event = FakeEvent([False, True])
    at = datetime(2026, 12, 3, 9, tzinfo=UTC)
    scheduler.next_wake = lambda now=None: (at, ["checkin"])
    scheduler.await_grace = lambda planned, now=None: True
    scheduler.run()
    assert seen == ["scheduled"]


def test_static_redlines_stdlib_only_single_direction_and_no_new_switches():
    sources = {p.name: p.read_text(encoding="utf-8") for p in PKG.glob("*.py")}
    # P1 三文件是内核必在项；P2 起同包扩展（upstream_tasks/upstream_errors 等），
    # 封闭集合断言改为「P1 内核必在 + 全包文件同等过红线」，不削弱 stdlib/单向/开关检查。
    assert sources and {"__init__.py", "core.py", "jitter.py"} <= set(sources)
    # P4 起新增 time（activity 上报消息 id）/ enum（travelOutcome）；P5 新增 os/subprocess/
    # pathlib（子进程协议）——均 stdlib，白名单按实际需要扩展，红线本身不削。
    allowed = {"__future__", "copy", "logging", "random", "threading",
               "contextlib", "dataclasses", "datetime", "typing", "hashlib", "json",
               "time", "enum", "os", "subprocess", "pathlib"}
    for name, text in sources.items():
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                assert all(a.name.split(".")[0] in allowed for a in node.names), name
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert (node.module or "").split(".")[0] in allowed, name
        assert "relay.json" not in text
        assert not any(k in text for k in ("dry_run", "skip_write", "safe_mode"))
    for name in ("config.py", "taskledger.py", "pool.py", "auth.py", "upstream.py",
                 "upstream_refresh.py", "prod_transport.py", "writer_owner.py"):
        tree = ast.parse((PKG.parent / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all("scheduler" not in a.name for a in node.names), name
            elif isinstance(node, ast.ImportFrom):
                assert node.module is None or "scheduler" not in node.module, name
                assert not any(a.name == "scheduler" for a in node.names), name
