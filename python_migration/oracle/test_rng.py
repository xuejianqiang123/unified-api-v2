"""FakeRNG 真实单测：固定种子可重放、调用可追踪、无真实 sleep。"""
from __future__ import annotations

import time

import pytest

from rng import FakeRNG

_SEED_42_SEQUENCE = [81, 14, 3, 94, 35, 31, 28, 17]
_SEED_7_SEQUENCE = [41, 19, 50, 83, 6, 9, 68, 12]


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbid(*args: object, **kwargs: object) -> None:
        pytest.fail("FakeRNG 单测中禁止调用真实 time.sleep")

    monkeypatch.setattr(time, "sleep", forbid)


def test_fixed_seed_produces_known_sequence() -> None:
    rng = FakeRNG(42)
    assert [rng.int64(100) for _ in range(8)] == _SEED_42_SEQUENCE
    assert rng.seed == 42
    assert len(rng.calls) == 8
    assert rng.calls[0] == {"method": "int64", "n": 100, "result": 81}


def test_same_seed_replays_and_reset_restores_state() -> None:
    first = FakeRNG(42)
    first_values = [first.int64(100) for _ in range(8)]

    second = FakeRNG(42)
    assert [second.int64(100) for _ in range(8)] == first_values

    first.reset()
    assert first.calls == []
    assert [first.int64(100) for _ in range(8)] == _SEED_42_SEQUENCE

    rng7 = FakeRNG(7)
    assert [rng7.int64(100) for _ in range(8)] == _SEED_7_SEQUENCE


def test_bounds_choice_and_invalid_arguments() -> None:
    rng = FakeRNG(123)
    for n in (1, 2, 7, 100):
        for _ in range(50):
            assert 0 <= rng.int64(n) < n
    assert 0.0 <= rng.random() < 1.0

    items = ["a", "b", "c", "d"]
    chosen = [rng.choice(items) for _ in range(20)]
    assert set(chosen) <= set(items)

    with pytest.raises(ValueError):
        rng.int64(0)
    with pytest.raises(ValueError):
        rng.int64(-5)
    with pytest.raises(ValueError):
        rng.choice([])
