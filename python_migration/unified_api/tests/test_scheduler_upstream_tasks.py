"""P2 上游调用面单测：逐端点对照 Go upstream/*.go 调用序（R1 高风险点）。

每端点锁死三项：HTTP 方法 + 路径（含 /billing/meter/* 404 回落）+ 请求体；
信封 code!=0 / HTTP>=400 错误分类走 upstream.classify（TaskError 三元组）。
transport 用 relay.FakeTransport（预设响应序列 + calls 记录），零真实网络。
"""
from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import pytest

from python_migration.unified_api import auth, relay, upstream
from python_migration.unified_api.scheduler import upstream_tasks as ut

CST = timezone(timedelta(hours=8))


def _acct(realm="cn", uid="u1"):
    return auth.Auth(uid=uid, realm=realm, access_token="t")


def _ok(data=None):
    return relay.Response(200, json.dumps({"code": 0, "data": data or {}}).encode())


def _tasks(responses, **kw):
    tr = relay.FakeTransport(responses)
    return ut.UpstreamTasks(tr, **kw), tr


def _sent(tr, idx=0):
    c = tr.calls[idx]
    return c["method"], c["url"], json.loads(base64.b64decode(c["body_b64"]) or b"{}")


# ---- billing 域 ----

def test_report_chat_activity_full_event_and_user_id():
    tasks, tr = _tasks([_ok()])
    tasks.report_chat_activity(_acct(), "conv-1", "req-1")
    method, url, body = _sent(tr)
    assert method == "POST" and url.endswith("/v2/report")
    assert url.startswith("https://www.codebuddy.cn")
    ev = body[0]
    assert ev["eventCode"] == "chat_request_send" and ev["userId"] == "u1"
    assert ev["conversationId"] == "conv-1" and ev["requestId"] == "req-1"
    # Go report.go:45-82 全字段（勿用最小 3 字段）
    assert len(ev) == 36
    assert ev["mode"] == "craft" and ev["requestModelId"] == "deepseek-v4-flash"
    assert ev["rootRequestId"] == ev["parentConversationId"] == "conv-1"


def test_report_request_id_falls_back_to_conversation():
    tasks, tr = _tasks([_ok()])
    tasks.report_chat_activity(_acct(), "conv-2")
    assert _sent(tr)[2][0]["requestId"] == "conv-2"


def test_daily_checkin_cn_uses_v2_only():
    tasks, tr = _tasks([_ok()])
    tasks.daily_checkin(_acct(realm="cn"))
    method, url, body = _sent(tr)
    assert method == "POST" and url.endswith("/v2/billing/meter/daily-checkin")
    assert body == {} and len(tr.calls) == 1


def test_daily_checkin_global_404_falls_back_to_v2():
    tasks, tr = _tasks([relay.Response(404, b"not found"), _ok()])
    tasks.daily_checkin(_acct(realm="global"))
    assert tr.calls[0]["url"].endswith("/billing/meter/daily-checkin")
    assert "/v2/" not in tr.calls[0]["url"]
    assert tr.calls[1]["url"].endswith("/v2/billing/meter/daily-checkin")
    assert len(tr.calls) == 2


def test_daily_checkin_global_no_fallback_when_first_ok():
    tasks, tr = _tasks([_ok()])
    tasks.daily_checkin(_acct(realm="global"))
    assert len(tr.calls) == 1 and "/v2/" not in tr.calls[0]["url"]


def test_get_user_resource_body_shape_and_404_fallback():
    now = datetime(2026, 12, 3, 9, tzinfo=CST)
    tasks, tr = _tasks([_ok({"Response": {"Data": {"Accounts": []}}})],
                       now_fn=lambda: now)
    out = tasks.get_user_resource(_acct(realm="cn"))
    method, url, body = _sent(tr)
    assert method == "POST" and url.endswith("/v2/billing/meter/get-user-resource")
    assert body["PageNumber"] == 1 and body["PageSize"] == 100
    assert body["ProductCode"] == "p_tcaca" and body["Status"] == [0, 3]
    assert body["PackageEndTimeRangeBegin"] == "2026-12-03 09:00:00"
    assert out == {"Response": {"Data": {"Accounts": []}}}


def test_checkin_activity_status_post_empty_body():
    tasks, tr = _tasks([_ok({"active": True, "end_time": "2026-12-31 23:59:59"})])
    out = tasks.checkin_activity_status(_acct(realm="cn"))
    method, url, body = _sent(tr)
    assert method == "POST" and body == {}
    assert url.endswith("/v2/billing/meter/checkin-activity-status")
    assert out["active"] is True


def test_claim_gift_and_compensation_credit():
    tasks, tr = _tasks([_ok({"credit": 100}), _ok({"credit": 50})])
    assert tasks.claim_gift(_acct()) == 100
    assert tasks.claim_compensation(_acct()) == 50
    assert tr.calls[0]["url"].endswith("/billing/meter/claim-gift")
    assert tr.calls[1]["url"].endswith("/billing/meter/claim-compensation")
    assert all(_sent(tr, i)[0] == "POST" for i in (0, 1))


# ---- growth 域：base 分流 ----

def test_growth_endpoints_use_chat_base():
    tasks, tr = _tasks([_ok({"streak": {"days": 7}})])
    tasks.growth_streak(_acct(realm="cn"))
    method, url, body = _sent(tr)
    assert method == "GET" and body == {}
    assert url.startswith("https://copilot.tencent.com")
    assert url.endswith("/activity/growth/streak")


def test_growth_reward_state_and_with_cards_share_streak_endpoint():
    tasks, tr = _tasks([
        _ok({"streak": {"days": 7}, "redemption_status": {"tier_7d_status": "claimed"}}),
        _ok({"streak": {"days": 7}, "makeup_cards": {"balance": 2, "max": 5}}),
    ])
    state = tasks.growth_reward_state(_acct())
    cards = tasks.growth_streak_with_cards(_acct())
    assert state["redemption_status"]["tier_7d_status"] == "claimed"
    assert cards["makeup_cards"]["balance"] == 2
    assert all(tr.calls[i]["url"].endswith("/activity/growth/streak") for i in (0, 1))


def test_redeem_and_draw_bodies_with_client_token():
    tasks, tr = _tasks([_ok({"credit_granted": 10}), _ok({"prize_type": "credit"})])
    tasks.growth_redeem(_acct(), "7d", client_token="redeem-7d-abc")
    tasks.growth_lottery_draw(_acct(), client_token="draw-abc")
    assert _sent(tr, 0)[2] == {"tier": "7d", "client_token": "redeem-7d-abc"}
    assert _sent(tr, 1)[2] == {"client_token": "draw-abc"}
    assert tr.calls[0]["url"].endswith("/activity/growth/redeem")
    assert tr.calls[1]["url"].endswith("/activity/growth/lottery/draw")


def test_redeem_and_draw_autogen_client_token_is_unique():
    tasks, tr = _tasks([_ok(), _ok()])
    tasks.growth_redeem(_acct(), "14d")
    tasks.growth_lottery_draw(_acct())
    t1, t2 = (_sent(tr, i)[2]["client_token"] for i in (0, 1))
    assert t1.startswith("redeem-14d-") and t2.startswith("draw-")
    assert t1 != t2 and len(t1.split("-")[-1]) == 32  # session.NewMessageID 32-hex


def test_lottery_chances_and_heatmap():
    tasks, tr = _tasks([_ok({"balance": 3}), _ok({"cells": [{"date": "2026-12-02", "score": 0}]})])
    assert tasks.growth_lottery_chances(_acct()) == 3
    cells = tasks.growth_heatmap(_acct())
    assert cells[0]["score"] == 0
    assert tr.calls[0]["url"].endswith("/activity/growth/lottery/chances")
    assert tr.calls[1]["url"].endswith("/activity/growth/heatmap")


def test_makeup_card_use_body():
    tasks, tr = _tasks([_ok()])
    tasks.use_makeup_card(_acct(), "2026-12-02")
    assert _sent(tr)[2] == {"target_date": "2026-12-02"}
    assert tr.calls[0]["url"].endswith("/activity/growth/makeup-cards/use")


# ---- growth 域：buddy / travel ----

def test_buddy_info_null_is_no_cat():
    tasks, tr = _tasks([_ok({"buddy": None}), _ok({"buddy": {}})])
    assert tasks.buddy_info(_acct()) is None
    assert tasks.buddy_info(_acct()) is None


def test_buddy_info_returns_buddy():
    tasks, tr = _tasks([_ok({"buddy": {"id": 42, "name": "cat"}})])
    assert tasks.buddy_info(_acct())["id"] == 42


def test_buddy_first_and_agreement_bodies():
    tasks, tr = _tasks([_ok(), _ok()])
    tasks.buddy_first(_acct())
    tasks.buddy_agreement(_acct())
    assert _sent(tr, 0)[2] == {}
    assert _sent(tr, 1)[2] == {"agree": True}
    assert tr.calls[0]["url"].endswith("/activity/growth/buddy/first")
    assert tr.calls[1]["url"].endswith("/activity/growth/buddy/agreement")


def test_travel_status_depart_claim_call_order():
    tasks, tr = _tasks([
        _ok({"state": "idle", "location_id": 4, "record_id": 9}),
        _ok(),
        _ok({"reward_credit": 66}),
    ])
    st = tasks.travel_status(_acct())
    assert st["state"] == "idle"
    tasks.travel_depart(_acct(), 4)
    assert tasks.travel_claim(_acct(), 9) == 66
    assert _sent(tr, 1)[2] == {"location_id": 4}
    assert _sent(tr, 2)[2] == {"record_id": 9}
    assert tr.calls[0]["method"] == "GET" and tr.calls[1]["method"] == "POST"
    assert tr.calls[0]["url"].endswith("/activity/growth/buddy/travel/status")
    assert tr.calls[1]["url"].endswith("/activity/growth/buddy/travel/depart")
    assert tr.calls[2]["url"].endswith("/activity/growth/buddy/travel/claim")


# ---- 头族保真（Bug #4）：BillingHeaders = Authorization Bearer + 单段 billingUA ----

def test_billing_call_carries_bearer_and_billing_ua():
    # Go billingJSON（report.go:39）→ BillingHeaders（headers.go:406）：Authorization
    # Bearer 首位、UA 单段 billingUA、X-User-Id；**不走 CommonHeaders**（无
    # X-Machine-ID/X-Requested-With）。Bug #4 曾误用 business_headers（无 Authorization）
    # → 真实出站 401「登录态已失效」。
    tasks, tr = _tasks([_ok()])
    tasks.daily_checkin(_acct(uid="u1"))
    h = tr.calls[0]["headers"]
    assert h.get("Authorization") == "Bearer t", f"🔴 billing 出站缺 Authorization: {sorted(h)}"
    assert h.get("X-User-Id") == "u1"
    assert h.get("User-Agent") == "WorkBuddy/5.5.4"  # billingUA 单段，无 CLI 段
    assert "X-Machine-ID" not in h and "X-Requested-With" not in h


def test_growth_call_also_carries_bearer_authorization():
    # Go growthJSON（travel.go:59）同走 BillingHeaders：growth 域同样带 Bearer（两域统一）。
    tasks, tr = _tasks([_ok({"streak": {"days": 1}})])
    tasks.growth_streak(_acct(uid="u1"))
    assert tr.calls[0]["headers"].get("Authorization") == "Bearer t"


def test_billing_headers_enterprise_domain_and_global_language():
    a = auth.Auth(uid="u1", realm="global", access_token="t",
                  enterprise_id="ent-1", domain="www.workbuddy.ai")
    tasks, tr = _tasks([_ok()])
    tasks.daily_checkin(a)
    h = tr.calls[0]["headers"]
    assert h["X-Enterprise-Id"] == "ent-1" and h["X-Tenant-Id"] == "ent-1"
    assert h["X-Domain"] == "www.workbuddy.ai"
    assert h["Accept-Language"] == "en-US"


# ---- 错误分类 / 信封 ----

def test_business_code_nonzero_raises_task_error():
    tasks, tr = _tasks([relay.Response(200, json.dumps(
        {"code": 10001, "msg": "今天已签到"}).encode())])
    with pytest.raises(ut.TaskError) as ei:
        tasks.daily_checkin(_acct())
    assert ei.value.status == 200 and "今天已签到" in ei.value.msg
    assert tasks.is_already_checkin(ei.value) is True


def test_http_400_classified_via_upstream_classify():
    tasks, tr = _tasks([relay.Response(400, b'{"msg":"bad params"}')])
    with pytest.raises(ut.TaskError) as ei:
        tasks.growth_streak(_acct())
    assert ei.value.status == 400
    assert ei.value.kind in (upstream.ErrKind.CLIENT, upstream.ErrKind.BAD_PARAMS)


def test_already_checkin_only_recognizes_typed_error():
    # Go client.go:1704-1708：errors.As(*Error) + msg 关键词，不看 status；
    # 网络层/解析层非 *Error（此处 ValueError）不得当幂等成功。
    typed = ut.TaskError(upstream.ErrKind.CLIENT, 200, "today already checked in")
    assert ut.UpstreamTasks.is_already_checkin(typed) is True
    assert ut.UpstreamTasks.is_already_checkin(
        ut.TaskError(upstream.ErrKind.SERVER, 500, "已签到")) is True
    assert ut.UpstreamTasks.is_already_checkin(ValueError("already")) is False
    assert ut.UpstreamTasks.is_already_checkin(None) is False


def test_global_disabled_escape_hatch_forces_cn_paths():
    # Go globalOn = GlobalEnabled && Realm()==global；开关关闭 → 恒 CN 基域 + 仅 /v2 路径
    tasks, tr = _tasks([_ok(), _ok()], global_enabled=False)
    tasks.daily_checkin(_acct(realm="global"))
    tasks.growth_streak(_acct(realm="global"))
    assert tr.calls[0]["url"].startswith("https://www.codebuddy.cn")
    assert tr.calls[0]["url"].endswith("/v2/billing/meter/daily-checkin")
    assert tr.calls[1]["url"].startswith("https://copilot.tencent.com")
    assert len(tr.calls) == 2


def test_global_base_routing():
    tasks, tr = _tasks([_ok(), _ok()],
                       chat_base_global="https://g.example",
                       billing_base_global="https://gb.example")
    tasks.growth_streak(_acct(realm="global"))
    tasks.daily_checkin(_acct(realm="global"))
    assert tr.calls[0]["url"].startswith("https://g.example")
    assert tr.calls[1]["url"].startswith("https://gb.example")


def test_yesterday_cst_before_add_date():
    # 先 In(CST) 再减日：UTC 2026-12-03 00:30 → CST 12-03 08:30 → 昨日 12-02
    now = datetime(2026, 12, 3, 0, 30, tzinfo=timezone.utc)
    assert ut.UpstreamTasks.yesterday_cst(now) == "2026-12-02"
