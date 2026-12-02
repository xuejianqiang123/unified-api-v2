"""P2 错误正常态判定单测：逐条镜像 Go upstream/*_test.go 幂等判据。

锁死 status+marker 双条件（网络层/解析层错误不得当幂等成功，防停机补跑误记 already）
与 HeatmapDayScore 的 date 前 10 位比较口径（growth_bonus.go:88-95）。
"""
from __future__ import annotations

from python_migration.unified_api.scheduler import upstream_errors as ue


class E:
    """轻量 *Error 替身（Go upstream.Error 三元组）。"""

    def __init__(self, status, msg):
        self.status = status
        self.msg = msg


def test_is_business_error_requires_status_and_marker():
    assert ue.is_business_error(E(409, "duplicate claim"), 409, "duplicate") is True
    assert ue.is_business_error(E(400, "duplicate claim"), 409, "duplicate") is False
    assert ue.is_business_error(E(409, "other"), 409, "duplicate") is False
    assert ue.is_business_error(ValueError("duplicate"), 409, "duplicate") is False
    assert ue.is_business_error(None, 409, "duplicate") is False


def test_redeem_already_claimed_409_duplicate_or_yi_ling_qu():
    assert ue.is_redeem_already_claimed(E(409, "duplicate redemption")) is True
    assert ue.is_redeem_already_claimed(E(409, "本月已领取")) is True
    assert ue.is_redeem_already_claimed(E(403, "duplicate")) is False


def test_redeem_not_enough_days_403():
    assert ue.is_redeem_not_enough_days(E(403, "连续登录天数不足")) is True
    assert ue.is_redeem_not_enough_days(E(400, "连续登录天数不足")) is False
    assert ue.is_redeem_not_enough_days(E(403, "other")) is False


def test_lottery_no_chance_and_disabled_both_400():
    assert ue.is_lottery_no_chance(E(400, "insufficient lottery chance balance")) is True
    assert ue.is_lottery_no_chance(E(400, "lottery disabled")) is False
    assert ue.is_lottery_disabled(E(400, "lottery disabled")) is True
    assert ue.is_lottery_disabled(E(400, "insufficient lottery chance balance")) is False


def test_buddy_task_incomplete_400_marker():
    assert ue.is_buddy_task_incomplete(E(400, "first_buddy task not completed yet")) is True
    assert ue.is_buddy_task_incomplete(E(400, "First_Buddy Task Not Completed Yet")) is True
    assert ue.is_buddy_task_incomplete(E(403, "first_buddy task not completed yet")) is False


def test_already_checkin_fold_match():
    assert ue.is_already_checkin(E(200, "今天已签到")) is True
    assert ue.is_already_checkin(E(200, "Already checked in today")) is True
    assert ue.is_already_checkin(E(200, "签到成功")) is False
    assert ue.is_already_checkin(ValueError("already")) is False
    assert ue.is_already_checkin(None) is False


def test_heatmap_day_score_first_10_chars():
    cells = [
        {"date": "2026-12-02T00:00:00+08:00", "score": 0},
        {"date": "2026-12-03", "score": 5},
        {"date": "", "score": 99},
    ]
    assert ue.heatmap_day_score(cells, "2026-12-02") == (0, True)
    assert ue.heatmap_day_score(cells, "2026-12-03") == (5, True)
    assert ue.heatmap_day_score(cells, "2026-12-04") == (0, False)
    assert ue.heatmap_day_score([], "2026-12-02") == (0, False)


def test_heatmap_day_score_non_int_score_clamped():
    cells = [{"date": "2026-12-02", "score": "oops"}]
    assert ue.heatmap_day_score(cells, "2026-12-02") == (0, True)
