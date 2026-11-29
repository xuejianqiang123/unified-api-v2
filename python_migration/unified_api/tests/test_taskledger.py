"""G3b taskledger 单测：固定 CST、omitempty、FakeFS 落盘与并发。"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import taskledger
from python_migration.unified_api.testkit import FakeFS, LogSink


def test_fixed_cst_tzinfo_not_zoneinfo():
    assert taskledger.CST.tzname(None) == "CST"
    assert taskledger.CST.utcoffset(None) == timedelta(hours=8)
    t = datetime(2026, 9, 27, 1, 0, tzinfo=timezone.utc)
    assert taskledger.day(t) == "2026-09-27"


def test_go_time_whole_seconds_and_nano_trim():
    t = datetime(2026, 9, 27, 9, 15, tzinfo=taskledger.CST)
    assert taskledger.go_time(t) == "2026-09-27T09:15:00+08:00"
    t2 = t.replace(microsecond=123400)
    assert taskledger.go_time(t2) == "2026-09-27T09:15:00.1234+08:00"


def test_retry_state_next_omitted_when_none():
    assert taskledger.RetryState("2026-09-27", 1, None).as_dict() == {
        "day": "2026-09-27", "used": 1,
    }


def test_persist_uses_tmp_rename_no_fsync_and_mode_0600():
    clock = FakeClock()
    fs = FakeFS(clock, dirs=["auths"])
    log = LogSink()
    st = taskledger.Store("auths/ledger.json", fs=fs, clock=clock, log=log)
    st.Record(taskledger.Run(kind="checkin", total=1))
    ops = [c["op"] for c in fs.calls]
    assert "write_bytes" in ops and "rename" in ops
    wr = [c for c in fs.calls if c["op"] == "write_bytes"][-1]
    assert wr["args"]["mode"] == 0o600
    assert not any("fsync" in op for op in ops)
    rd = [c for c in fs.calls if c["op"] == "rename"][-1]
    assert rd["args"]["dst"] == "auths/ledger.json"


def test_record_and_retry_are_thread_safe():
    clock = FakeClock()
    st = taskledger.Store(fs=FakeFS(clock), clock=clock)
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def worker(i):
        try:
            barrier.wait()
            for j in range(50):
                st.Record(taskledger.Run(kind=f"k{i % 3}", total=j))
                st.PlanRetry(f"k{i % 3}", clock.now(), timedelta(minutes=1), 100)
                st.ConsumeRetry(f"k{i % 3}", clock.now() + timedelta(minutes=2))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert set(st.Runs()) == {"k0", "k1", "k2"}
