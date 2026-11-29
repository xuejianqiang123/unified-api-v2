"""G3f upstream 三段协议壳单测：AND 判据、I/O 不在锁内、并发快照 explore。"""
from __future__ import annotations

import json

import pytest

from python_migration.unified_api import auth, upstream_refresh as up
from python_migration.unified_api.testkit import ConcurrencySnapshot, FakeFS, Step


def _ok(**data):
    return json.dumps({"code": 0, "data": data}).encode("utf-8")


def test_no_refresh_token_skips_io():
    a = auth.Auth(access_token="at", refresh_token="  ")
    t = up.FakeTransport(200, _ok(accessToken="new"))
    with pytest.raises(up.RefreshError, match="^no refreshToken$"):
        up.refresh_token(a, t)
    assert t.calls == []


def test_io_is_not_under_lock_and_timeout_is_30s():
    a = auth.Auth(access_token="at", refresh_token="rt")
    held: list[bool] = []

    def on_send(req):
        held.append(a._lock.locked())
        assert req.timeout_seconds == 30.0

    t = up.FakeTransport(200, _ok(accessToken="new-at", refreshToken="new-rt",
                                  expiresIn=3600), on_send=on_send)
    up.refresh_token(a, t, now_fn=lambda: 1000.0)
    assert held == [False]
    assert (a.access_token, a.refresh_token, a.expires_at) == ("new-at", "new-rt", 4600)


def test_temp_auth_does_not_copy_lock():
    a = auth.Auth(access_token="at", refresh_token="rt", uid="u1")
    seen: dict[str, object] = {}

    def header_fn(temp):
        seen["temp"] = temp
        return {"X-Refresh-Token": temp.refresh_token}

    t = up.FakeTransport(200, _ok(accessToken="new"))
    up.refresh_token(a, t, header_fn=header_fn)
    temp = seen["temp"]
    assert isinstance(temp, auth.Auth)
    assert temp is not a and temp._lock is not a._lock
    assert temp.uid == "u1" and temp.refresh_token == "rt"


def test_explore_finds_other_refresh_completed_interleaving():
    """explore 枚举交错；有'另一刷新已完成'交错时 AND 判据必须放弃写回。"""
    snap = ConcurrencySnapshot(FakeFS())
    a = auth.Auth(access_token="at", refresh_token="rt")
    mu = snap.lock("mu")

    def refresh():
        yield from mu.acquire("T1")
        rt_snap, at_before = a.refresh_token, a.access_token
        yield Step("check", "T1", {"phase": "snapshot"})
        yield from mu.release("T1")
        yield Step("io", "T1", {"phase": "network"})
        yield from mu.acquire("T1")
        guard = up.and_guard(a, at_before, rt_snap)
        yield Step("check", "T1", {"phase": "and", "guard": guard})
        if not guard:
            a.access_token, a.refresh_token = "new-at", "new-rt"
            yield Step("write", "T1", {"phase": "writeback"})
        yield from mu.release("T1")
        yield Step("check", "T1", {"final_at": a.access_token, "final_rt": a.refresh_token})

    def other():
        yield from mu.acquire("T2")
        a.access_token, a.refresh_token = "other-at", "other-rt"
        yield Step("write", "T2", {"phase": "other_writeback"})
        yield from mu.release("T2")

    # 先注册 T2 再注册 T1：ConcurrencySnapshot.explore 按 task 序列去重，
    # 反序注册才能让默认 FIFO 前缀与交错前缀产生不同序列，从而枚举到
    # "T1 快照 → T1 I/O → T2 写回 → T1 AND 判据" 的关键交错。
    snap.add("T2", other)
    snap.add("T1", refresh)
    results = snap.explore(max_depth=15)
    assert results, "explore 未返回结果"
    saw_guard = False
    for r in results:
        snap.assert_invariants(r)  # 无持锁跨 I/O、无自锁
        and_steps = [s for s in r.steps if s.detail.get("phase") == "and"]
        finals = [s.detail for s in r.steps if "final_at" in s.detail]
        if and_steps and and_steps[-1].detail["guard"] is True:
            saw_guard = True
            assert finals and finals[-1]["final_at"] == "other-at"
            assert finals[-1]["final_rt"] == "other-rt"
    assert saw_guard, "未覆盖'另一刷新已完成'交错"


def test_and_guard_truth_table():
    a = auth.Auth(access_token="at", refresh_token="rt")
    assert up.and_guard(a, "at", "rt") is False
    a.access_token = "changed"
    assert up.and_guard(a, "at", "rt") is False  # 只有 AT 变 → 不放弃
    a.refresh_token = "changed"
    assert up.and_guard(a, "at", "rt") is True   # 两者都变 → 放弃
