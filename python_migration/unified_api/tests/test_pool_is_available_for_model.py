"""账号池接线批地基 PR1 step①：is_available_for_model 只读探针单测。

验收断言（Spec §1 验收 4）：调用前后 last_used / used_seq / pick_seq 不变（防 G1 冻结
时钟与 LRU 全序污染）；判据与 pick_by_uid_for_model 同（groups/健康/在途三重），
但不产生任何写副作用。禁止拿 pick_by_uid_for_model 当探针（它有 last_used=now 副作用）。
"""
from __future__ import annotations

from python_migration.oracle.clock import FakeClock
from python_migration.unified_api import pool
from python_migration.unified_api.testkit import FakeFS


def mk(**kw):
    clock = kw.pop("clock", FakeClock())
    fs = kw.pop("fs", FakeFS(clock))
    return pool.Pool(clock=clock, fs=fs, **kw), clock, fs


def test_is_available_no_side_effects():
    p, _, _ = mk()
    p.add("u1", groups=["g1"])
    e = p.by_uid["u1"]
    before = (e.last_used, e.used_seq, p.pick_seq)
    assert p.is_available_for_model("u1", "model-a", ["g1"]) is True
    assert (e.last_used, e.used_seq, p.pick_seq) == before  # 三态全不变（只读）


def test_pick_by_uid_for_model_does_mutate_contrast():
    # 反证：pick_by_uid_for_model 有副作用——正是禁拿它当探针的原因
    p, _, _ = mk()
    p.add("u1", groups=["g1"])
    e = p.by_uid["u1"]
    before = (e.last_used, e.used_seq, p.pick_seq)
    assert p.pick_by_uid_for_model("u1", "model-a", ["g1"]) is True
    assert (e.last_used, e.used_seq, p.pick_seq) != before


def test_is_available_groups_filter():
    p, _, _ = mk()
    p.add("u1", groups=["g1"])
    assert p.is_available_for_model("u1", "model-a", ["g1"]) is True
    assert p.is_available_for_model("u1", "model-a", ["g2"]) is False
    assert p.is_available_for_model("u1", "model-a", []) is True  # 空 groups = 不受限


def test_is_available_missing_uid_false():
    p, _, _ = mk()
    assert p.is_available_for_model("nobody", "model-a") is False


def test_is_available_disabled_false():
    p, _, _ = mk()
    p.add("u1")
    p.disable("u1", "test")
    assert p.is_available_for_model("u1", "model-a") is False


def test_is_available_model_cooldown_false():
    p, _, _ = mk()
    p.add("u1")
    # 直接置模型冷却判据（与 healthy_for_model/model_cooled 同口径：until > now）
    e = p.by_uid["u1"]
    from datetime import timedelta
    e.model_cooldowns["model-a"] = {"until": p._now() + timedelta(minutes=5), "hits": 1}
    assert p.is_available_for_model("u1", "model-a") is False
    assert p.is_available_for_model("u1", "model-b") is True


def test_is_available_inflight_full_false():
    p, _, _ = mk()
    p.add("u1")
    # 置在途到上限（entry limit 默认 >0）
    limit = p._limit(p.by_uid["u1"])
    if limit > 0:
        p._inflight["u1"] = limit
        assert p.is_available_for_model("u1", "model-a") is False
