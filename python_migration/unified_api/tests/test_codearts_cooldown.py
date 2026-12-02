"""codearts provider 级冷却单测（Go codearts_cooldown.go:20-69 逐字镜像）。

退避向量由 go run 实跑 Go 算法生成（非 Python 自算回填）：1→60,2→120,3→240,
4→480,5→960,6→1800,10/11/12/20→1800(30m cap)。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from python_migration.unified_api.codearts_cooldown import (
    CodeArtsCooldown, backoff_seconds)

_UTC = timezone.utc
_T0 = datetime(2026, 12, 3, 9, 0, tzinfo=_UTC)

# go run 实跑输出（2026-12-02，go1.26.1，Go backoff 算法逐字副本）
_GO_BACKOFF = {1: 60, 2: 120, 3: 240, 4: 480, 5: 960, 6: 1800,
               10: 1800, 11: 1800, 12: 1800, 20: 1800}


def test_go_backoff_vectors_bit_exact():
    for streak, secs in _GO_BACKOFF.items():
        assert backoff_seconds(streak) == secs, (streak, backoff_seconds(streak), secs)


def test_cooling_window_and_expiry():
    g = CodeArtsCooldown(now_fn=lambda: _T0)
    assert g.cooling() is False
    secs = g.note_rate_limit()
    assert secs == 60 and g.cooling() is True
    assert g.cooling(_T0 + timedelta(seconds=59)) is True
    assert g.cooling(_T0 + timedelta(seconds=60)) is False  # 到期（严格 <）


def test_streak_only_accumulates_inside_window():
    g = CodeArtsCooldown(now_fn=lambda: _T0)
    assert g.note_rate_limit() == 60  # streak=1
    assert g.note_rate_limit(_T0 + timedelta(seconds=10)) == 120  # 窗口内 streak=2
    # 第二次限流把窗口延到 T0+130；窗口外（T0+131）视为新一轮，从基数起算
    assert g.cooling(_T0 + timedelta(seconds=130)) is False
    assert g.note_rate_limit(_T0 + timedelta(seconds=131)) == 60


def test_success_clears_streak_but_not_window():
    g = CodeArtsCooldown(now_fn=lambda: _T0)
    g.note_rate_limit()
    g.note_success()
    snap = g.snapshot()
    assert snap["streak"] == 0
    assert snap["cooldown_seconds"] > 0  # 窗口仍在（不清窗口）
    # 成功后再限流：streak 从 1 起（基数）
    assert g.note_rate_limit(_T0 + timedelta(seconds=1)) == 60


def test_cap_at_30min():
    g = CodeArtsCooldown(now_fn=lambda: _T0)
    for i in range(1, 12):
        secs = g.note_rate_limit(_T0 + timedelta(seconds=i))
    assert secs == 1800  # 不超过 30m
