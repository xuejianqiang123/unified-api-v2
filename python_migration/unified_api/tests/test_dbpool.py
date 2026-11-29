"""G3a dbpool 单测：Clock 注入、Deterministic 真语义、threading.Lock 并发。"""
from __future__ import annotations

import threading

import pytest

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api.dbpool import Key, Options, Pool


def test_deterministic_uses_sorted_first_not_random():
    """Deterministic 必须取排序后首个；给一个会炸的 RNG 证明没走随机分支。"""
    class BoomRNG:
        def int64(self, n):
            raise AssertionError("Deterministic 模式不得调用 RNG")

    p = Pool(Options(deterministic=True), rng=BoomRNG())
    for name in ("c", "a", "b"):
        p.Add(Key(name, "k-" + name))
    assert p.Pick(None, False).Name() == "c"  # 添加顺序首个


def test_strict_priority_zero_is_lowest():
    p = Pool(Options(deterministic=True))
    p.Add(Key("unset", "k"))
    p.Add(Key("p2", "k", 2))
    p.Add(Key("p1", "k", 1))
    assert p.Pick(None, False).Name() == "p1"
    ok, order = p.SetPriorityOrder(["unset", "p2", "p1"])
    assert ok and order == ["unset", "p2", "p1"]
    assert p.Pick(None, False).Name() == "unset"


def test_cool_left_ms_exact_with_fake_clock():
    clock = FakeClock()
    p = Pool(Options(deterministic=True, rate_limit_cooldown=60.0), clock=clock)
    p.Add(Key("a", "ka"))
    p.NoteRateLimit("a", 60.0)
    st = p.Stats()[0]
    assert st.cooling is True
    assert st.cool_left_ms == 60_000
    clock.advance(10.0)
    assert p.Stats()[0].cool_left_ms == 50_000
    clock.advance(50.0)
    assert p.Stats()[0].cooling is False


def test_sticky_ttl_expires_on_clock_advance():
    clock = FakeClock()
    p = Pool(Options(deterministic=True, sticky_ttl=0.001), clock=clock)
    p.Add(Key("a", "ka"))
    p.BindSticky("conv", "a")
    assert p.ResolveSticky("conv") == ("a", True)
    clock.advance(0.05)
    assert p.ResolveSticky("conv") == ("", False)


def test_budget_sliding_window_recovers():
    clock = FakeClock()
    p = Pool(Options(deterministic=True, large_budget=1, large_window=60.0), clock=clock)
    p.Add(Key("a", "ka"))
    p.Add(Key("b", "kb"))
    p.NoteLarge("a")
    assert p.Pick(None, True).Name() == "b"
    clock.advance(61.0)
    assert p.Pick(None, True).Name() == "a"  # 滑窗过期后 a 重新可用（首个）


def test_nondeterministic_requires_injected_rng():
    p = Pool(Options())
    p.Add(Key("a", "ka"))
    with pytest.raises(RuntimeError):
        p.Pick(None, False)


def test_concurrent_add_and_pick_is_safe():
    """threading.Lock 镜像 Go sync.Mutex：并发 Add/Pick 不丢条目、无异常。"""
    p = Pool(Options(deterministic=True))
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def worker(i: int) -> None:
        try:
            barrier.wait()
            for j in range(50):
                p.Add(Key(f"k{i}", "v"))
                p.Pick(None, False)
                p.NoteSuccess(f"k{i}")
        except BaseException as exc:  # pragma: no cover - 失败时暴露
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert p.Len() == 8
