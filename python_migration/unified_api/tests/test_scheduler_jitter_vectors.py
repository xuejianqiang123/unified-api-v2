"""L1 P1 跨语言确定性向量（Spec §5 红线 8）。

下列期望值由 Go 1.26.1 实跑生成：算法逐字复制冷备树
`_backup/legacy-go-20261129/internal/scheduler/{scheduler.go,random_schedule.go}`
的 jitterOffset / fnv.New32a / nextFire / scheduledSlot，再用 `go run` 独立执行；
不是 Python 实现自算回填。任何一侧改动都必须与这些常量逐位对齐。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api.scheduler.jitter import (  # noqa: E402
    KINDS, KIND_INDEX, fnv1a_32, fire_at, jitter_offset, next_fire, scheduled_slot,
)

UTC = timezone.utc
CST = timezone(timedelta(hours=8))


def test_fnv1a_raw_vectors_from_go():
    vectors = {
        "": 2166136261,
        "checkin|2026-12-03T09": 1559143987,
        "depot-A|checkin|2026-12-03T09": 458704299,
        "cat|2026-12-04T01": 1669874635,
    }
    for text, expected in vectors.items():
        assert fnv1a_32(text) == expected
        assert fnv1a_32(text.encode("utf-8")) == expected


def test_kind_index_matches_go_iota():
    assert list(KIND_INDEX.values()) == list(range(6))
    assert [KIND_INDEX[k] for k in KINDS] == [0, 1, 2, 3, 4, 5]


def test_jitter_offset_vectors_from_go():
    vectors = [
        ("checkin", datetime(2026, 12, 3, 9, tzinfo=UTC), 30, "", 187),
        ("checkin", datetime(2026, 12, 3, 9, tzinfo=UTC), 30, "depot-A", 1299),
        ("activity", datetime(2026, 12, 3, 10, tzinfo=UTC), 10, "depot-A", 593),
        ("cat", datetime(2026, 12, 4, 1, tzinfo=UTC), 1440, "s", 75646),
        ("travel", datetime(2026, 12, 3, 21, tzinfo=UTC), 0, "", 0),
        ("checkin", datetime(2026, 12, 3, 9, tzinfo=CST), 60, "depot-A", 3099),
    ]
    for kind, nominal, minutes, salt, expected in vectors:
        got = jitter_offset(kind, nominal, minutes, salt).total_seconds()
        assert got == expected, (kind, nominal, minutes, salt, got, expected)


def test_jitter_salt_empty_is_zero_behavior_change():
    nominal = datetime(2026, 12, 3, 9, tzinfo=UTC)
    # salt 为空时 FNV 输入与引入盐之前逐字一致：无 "|" 前缀。
    expected = timedelta(seconds=fnv1a_32(f"checkin|{nominal:%Y-%m-%dT%H}") % 1800)
    assert jitter_offset("checkin", nominal, 30, "") == expected


def test_next_fire_vectors_from_go():
    vectors = [
        (datetime(2026, 12, 3, 9, 30, tzinfo=UTC), [9, 21], "checkin", 30, "",
         datetime(2026, 12, 3, 21, 15, 57, tzinfo=UTC)),
        (datetime(2026, 12, 3, 21, 0, tzinfo=UTC), [9, 21], "checkin", 30, "depot-A",
         datetime(2026, 12, 3, 21, 26, 37, tzinfo=UTC)),
    ]
    for now, hours, kind, minutes, salt, expected in vectors:
        assert next_fire(now, hours, kind, minutes, salt) == expected


def test_next_fire_rolls_to_tomorrow_with_fresh_offset():
    # 今天 9 点的名义时点已过 → 用明天的名义时点重算偏移，不串日期。
    now = datetime(2026, 12, 3, 23, 59, tzinfo=UTC)
    got = next_fire(now, [9], "checkin", 30, "depot-A")
    assert got is not None and got.date() == datetime(2026, 12, 4, tzinfo=UTC).date()
    assert got > now
    assert got.hour == 9  # 30 分钟窗口内，最大偏移 29:59


def test_scheduled_slot_vectors_from_go():
    day = datetime(2026, 12, 3, tzinfo=UTC)
    vectors = [
        (9, "checkin", "", 60, datetime(2026, 12, 3, 9, 45, 11, tzinfo=UTC)),
        (9, "checkin", "depot-A", 60, datetime(2026, 12, 3, 9, 24, 9, tzinfo=UTC)),
        (21, "travel", "depot-A", 15, datetime(2026, 12, 3, 21, 12, 26, tzinfo=UTC)),
        (1, "cat", "depot-A", 1, datetime(2026, 12, 3, 1, 1, 0, tzinfo=UTC)),
        (12, "school", "depot-A", 0, datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)),
        (12, "activity", "depot-A", 120, datetime(2026, 12, 3, 12, 41, 15, tzinfo=UTC)),
    ]
    for hour, kind, seed, minutes, expected in vectors:
        got = scheduled_slot(day, hour, kind, seed, minutes)
        assert got == expected, (hour, kind, seed, minutes, got, expected)


def test_scheduled_slot_minutes_clamped_to_smaller_than_next_hour():
    day = datetime(2026, 12, 3, tzinfo=UTC)
    # Go: minutes>60 夹到 60，秒数再夹到 3599，最后槽位 12:59:59 不越到 13 点。
    assert scheduled_slot(day, 12, "activity", "s", 120) == scheduled_slot(
        day, 12, "activity", "s", 60)
    at = scheduled_slot(day, 12, "activity", "s", 60)
    assert at.hour == 12 and at.minute <= 59


def test_scheduled_slot_is_deterministic_across_restarts():
    day = datetime(2026, 12, 3, tzinfo=UTC)
    first = scheduled_slot(day, 9, "checkin", "depot-A", 60)
    assert first == scheduled_slot(day, 9, "checkin", "depot-A", 60)
    assert first != scheduled_slot(day, 9, "travel", "depot-A", 60)


def test_fire_at_switches_between_slot_and_jitter_modes():
    now = datetime(2026, 12, 3, 8, 0, tzinfo=UTC)
    slot = fire_at(now, [9], "checkin", random_delay_minutes=60, random_delay_seed="depot-A")
    jitter = fire_at(now, [9], "checkin", jitter_minutes=30, jitter_salt="depot-A")
    assert slot == datetime(2026, 12, 3, 9, 24, 9, tzinfo=UTC)
    assert jitter == jitter_offset("checkin", datetime(2026, 12, 3, 9, tzinfo=UTC),
                                   30, "depot-A") + datetime(2026, 12, 3, 9, tzinfo=UTC)
