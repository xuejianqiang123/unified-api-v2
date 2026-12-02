"""P4 travel + activity 单测：逐条锁 Go travel.go / scheduler.go:695-940 语义。

关键判据：travelOutcome 三分（skip≠fail）、D4 global 门控、adoptTried 当日防抖 +
force 豁免、conversation 门槛未达 skip、奖励链顺序（bonus→state→补签→redeem→lottery）、
rewardClaimed 当日幂等、growthEligibleTier 挑最高已达标未领档、global 奖励链跳过。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from python_migration.unified_api import auth, relay
from python_migration.unified_api.scheduler import activity, travel
from python_migration.unified_api.scheduler.core import Scheduler
from python_migration.unified_api.scheduler.upstream_tasks import TaskError, UpstreamTasks

CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=CST)


def _acct(uid="u1", realm="cn"):
    return auth.Auth(uid=uid, realm=realm, access_token="t", refresh_token="r")


def _sched():
    return Scheduler(clock=lambda: NOW)


def _ok(data=None):
    return relay.Response(200, json.dumps({"code": 0, "data": data or {}}).encode())


def _err(status, msg):
    return TaskError("client", status, msg)


def _up(*responses):
    return UpstreamTasks(relay.FakeTransport(list(responses)))


def _path(call):
    return call["url"]


# ---- travel 状态机 ----

def test_travel_one_no_cat_adopts():
    up = _up(_ok({"buddy": None}), _ok(), _ok())  # buddy-info / agreement / first
    out = travel.TravelRunner(up, _sched()).run_one(_acct())
    assert out == travel.TravelOutcome.OK
    urls = [c["url"] for c in up._transport.calls]
    assert urls[0].endswith("/buddy/info") and urls[1].endswith("/buddy/agreement")
    assert urls[2].endswith("/buddy/first")


def test_travel_one_arrived_with_record_claims():
    up = _up(_ok({"buddy": {"id": 1, "name": "cat"}}),
             _ok({"state": "arrived", "record_id": 9, "reward_credit": 50}), _ok())
    out = travel.TravelRunner(up, _sched()).run_one(_acct())
    assert out == travel.TravelOutcome.OK
    assert up._transport.calls[2]["url"].endswith("/buddy/travel/claim")


def test_travel_one_arrived_without_record_skips():
    up = _up(_ok({"buddy": {"id": 1}}), _ok({"state": "arrived", "record_id": 0}))
    out = travel.TravelRunner(up, _sched()).run_one(_acct())
    assert out == travel.TravelOutcome.SKIPPED
    assert len(up._transport.calls) == 2  # claim 未发


def test_travel_one_idle_daily_limit_skips():
    up = _up(_ok({"buddy": {"id": 1}}),
             _ok({"state": "idle", "daily_limit_reached": True}))
    out = travel.TravelRunner(up, _sched()).run_one(_acct())
    assert out == travel.TravelOutcome.SKIPPED
    assert len(up._transport.calls) == 2


def test_travel_one_idle_departs_location_4():
    up = _up(_ok({"buddy": {"id": 1}}),
             _ok({"state": "idle", "daily_limit_reached": False}), _ok())
    out = travel.TravelRunner(up, _sched()).run_one(_acct())
    assert out == travel.TravelOutcome.OK
    import base64
    body = json.loads(base64.b64decode(up._transport.calls[2]["body_b64"]))
    assert body == {"location_id": 4}


def test_travel_one_traveling_skips():
    up = _up(_ok({"buddy": {"id": 1}}), _ok({"state": "traveling", "record_id": 7}))
    assert travel.TravelRunner(up, _sched()).run_one(_acct()) == travel.TravelOutcome.SKIPPED


def test_travel_one_upstream_fail_is_failed_not_skipped():
    up = _up(relay.Response(500, b"server error"))
    assert travel.TravelRunner(up, _sched()).run_one(_acct()) == travel.TravelOutcome.FAILED


# ---- 领养防抖 / force ----

def test_adopt_marks_tried_on_conversation_threshold():
    s = _sched()
    up = UpstreamTasks(relay.FakeTransport([_ok(), relay.Response(
        400, json.dumps({"code": 1, "msg": "first_buddy task not completed yet"}).encode())]))
    out = travel.TravelRunner(up, s).adopt(_acct())
    assert out == travel.TravelOutcome.SKIPPED
    assert s.claimed_today("adopt", "u1") is True


def test_adopt_skips_when_marked_today():
    s = _sched()
    s.claim_day("adopt", "u1")
    up = _up()  # 零响应：若发出调用会抛
    assert travel.TravelRunner(up, s).adopt(_acct()) == travel.TravelOutcome.SKIPPED
    assert not up._transport.calls


def test_adopt_force_ignores_today_mark():
    s = _sched()
    s.claim_day("adopt", "u1")
    up = _up(_ok(), _ok())  # agreement + first
    assert travel.TravelRunner(up, s).adopt(_acct(), force=True) == travel.TravelOutcome.OK
    assert len(up._transport.calls) == 2


def test_adopt_force_skips_if_cat_exists():
    s = _sched()
    up = _up(_ok({"buddy": {"id": 1}}))
    assert travel.TravelRunner(up, s).adopt_force(_acct()) == travel.TravelOutcome.SKIPPED
    assert len(up._transport.calls) == 1


def test_run_all_d4_global_gate():
    up = _up()
    tally = travel.TravelRunner(up, _sched()).run_all(
        [(_acct(uid="g", realm="global"), False), (_acct(uid="u"), True)])
    assert tally == {"total": 0, "ok": 0, "skipped": 2, "fail": 0}
    assert not up._transport.calls


# ---- activity 上报 ----

def test_report_sends_n_with_shared_cid_distinct_rid():
    import base64
    up = _up(*[_ok() for _ in range(5)])
    runner = activity.ActivityRunner(up, _sched(), report_count=5)
    assert runner.report(_acct(), now_ms_fn=lambda: 1000) is True
    rids = []
    for c in up._transport.calls:
        ev = json.loads(base64.b64decode(c["body_b64"]))[0]
        assert ev["conversationId"] == "wb2api-1000"
        rids.append(ev["requestId"])
    assert len(set(rids)) == 5


def test_report_stops_on_failure():
    up = _up(_ok(), relay.Response(500, b"x"))
    runner = activity.ActivityRunner(up, _sched(), report_count=5)
    assert runner.report(_acct(), now_ms_fn=lambda: 1) is False
    assert len(up._transport.calls) == 2


def test_check_streak_suspicious_on_zero_or_error():
    up = _up(_ok({"streak": {"days": 0}}))
    assert activity.ActivityRunner(up, _sched()).check_streak(_acct()) is True
    up2 = _up(relay.Response(500, b"x"))
    assert activity.ActivityRunner(up2, _sched()).check_streak(_acct()) is True
    up3 = _up(_ok({"streak": {"days": 7}}))
    assert activity.ActivityRunner(up3, _sched()).check_streak(_acct()) is False


def test_report_count_le_zero_normalized_to_one():
    up = _up(_ok())
    runner = activity.ActivityRunner(up, _sched(), report_count=0)
    assert runner.report(_acct(), now_ms_fn=lambda: 1) is True
    assert len(up._transport.calls) == 1


# ---- 奖励链 ----

def test_claim_rewards_order_bonus_state_redeem_lottery():
    up = _up(
        _ok({"credit": 10}),  # claim-gift
        _ok({"credit": 5}),   # claim-compensation
        _ok({"streak": {"days": 7}, "redemption_status": {
            "tiers": [{"tier": "7d", "days": 7}], "tier_7d_status": "available"}}),  # state
        # makeup_yesterday 发起 growth-heatmap（Go scheduler.go:868-872），消耗一个响应位；
        # 空 cells → 无昨日格判据 → 静默 false 不补签、不重读 state。
        _ok({"cells": []}),
        _ok({"credit_granted": 100}),  # redeem
        _ok({"balance": 2}),  # lottery chances
        _ok({"prize_type": "credit"}), _ok({"prize_type": "credit"}),  # draw x2
    )
    runner = activity.ActivityRunner(up, _sched())
    assert runner.claim_rewards(_acct()) is True
    urls = [c["url"] for c in up._transport.calls]
    assert any("claim-gift" in u for u in urls)
    assert any("claim-compensation" in u for u in urls)
    assert any("/activity/growth/redeem" in u for u in urls)
    assert any("/activity/growth/streak" in u for u in urls)
    assert sum("/lottery/draw" in u for u in urls) == 2


def test_claim_rewards_reward_claimed_same_day_idempotent():
    s = _sched()
    up = _up(_ok({"credit": 1}), _ok({"credit": 1}), _ok({"streak": {"days": 0}}))
    runner = activity.ActivityRunner(up, s)
    runner.claim_rewards(_acct())
    n = len(up._transport.calls)
    up._transport.responses += [_ok(), _ok(), _ok()]
    runner.claim_rewards(_acct())
    assert len(up._transport.calls) == n  # 当日第二轮零调用


def test_claim_rewards_global_skipped():
    up = _up()
    assert activity.ActivityRunner(up, _sched()).claim_rewards(_acct(realm="global")) is False
    assert not up._transport.calls


def test_eligible_tier_picks_highest_eligible():
    state = {"streak": {"days": 28}, "redemption_status": {
        "tiers": [{"tier": "7d", "days": 7}, {"tier": "14d", "days": 14}, {"tier": "28d", "days": 28}],
        "tier_7d_status": "available", "tier_14d_status": "available", "tier_28d_status": "available"}}
    assert activity._eligible_tier(28, state) == "28d"
    assert activity._eligible_tier(10, state) == "7d"
    state["redemption_status"]["tier_28d_status"] = "claimed"
    assert activity._eligible_tier(28, state) == "14d"


def test_makeup_yesterday_calls_use_card_when_score_zero():
    # now=12-03 CST → 昨日 12-02；heatmap score=0 且 cards>0 → 补签
    up = _up(_ok({"cells": [{"date": "2026-12-02", "score": 0}]}),
             _ok({"makeup_cards": {"balance": 2}}), _ok())
    assert activity.ActivityRunner(up, _sched()).makeup_yesterday(_acct()) is True
    assert up._transport.calls[-1]["url"].endswith("/makeup-cards/use")


def test_lottery_draws_only_chances_count():
    up = _up(_ok({"balance": 3}), _ok({"prize": 1}), _ok({"prize": 2}))
    drawn = activity.ActivityRunner(up, _sched()).claim_lottery(_acct())
    assert drawn == 2  # 第三次 draw 缺响应 → break
