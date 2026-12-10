"""WorkBuddy 积分链路判据：Go packageRemainUsed 对账 + 临期分桶 + soft_rate 有界重试。

红因（判据阶段，2026-12-10 00:20 实测）：
- UpstreamTasks.get_user_resource() 只回原始信封 {"Response":...}，无 remain/expiring；
- CheckinRunner 读 res.get("remain", 0) → 恒 0 写入 state.json；
- /quota 回放 state.json → 面板恒 0（生产实测真值 1868 / 2016，面板 0）。
- 21:00 签到批失败明细为 resource: status=429 kind=soft_rate，签到主链已 already。

判据不触发任何签到写；仅只读查询、纯函数与注入替身。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from python_migration.unified_api import auth, relay, upstream
from python_migration.unified_api.scheduler import checkin as checkin_mod
from python_migration.unified_api.scheduler import upstream_tasks as ut

CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 10, 0, 0, tzinfo=CST)


def _acct(uid: str = "u1") -> auth.Auth:
    return auth.Auth(uid=uid, realm="cn", access_token="t", refresh_token="r")


def _ok(data=None) -> relay.Response:
    return relay.Response(200, json.dumps({"code": 0, "data": data or {}}).encode())


def _pack(**kw) -> dict:
    base = {"PackageName": "p", "CycleCapacitySize": 0, "CycleCapacityRemain": 0,
            "CycleCapacityUsed": 0, "CapacitySize": 0, "CapacityRemain": 0,
            "CapacityUsed": 0, "CycleEndTime": ""}
    base.update(kw)
    return base


def _raw(*packs: dict) -> dict:
    return {"Response": {"Data": {"Accounts": list(packs)}}}


# ---- V1-V3：Go packageRemainUsed / UserResourceDetailed 同形聚合 ----

def test_v1_summarize_aggregates_and_buckets_expiring():
    fn = getattr(ut, "summarize_user_resource", None)
    assert fn is not None, "缺 Go packageRemainUsed 同形聚合"
    data = _raw(
        _pack(CycleCapacitySize=100, CycleCapacityRemain=80,
              CycleEndTime="2026-12-10 01:00:00"),
        _pack(CycleCapacitySize=50, CycleCapacityRemain=30,
              CycleEndTime="2027-01-02 01:00:00"),
    )
    out = fn(data, now=NOW, soon_seconds=7 * 86400)
    assert out["remain"] == 110
    assert out["expiring"] == 80
    assert out["stable"] == 30


def test_v2_summarize_clamps_remain_like_go():
    fn = getattr(ut, "summarize_user_resource", None)
    assert fn is not None
    data = _raw(
        _pack(CycleCapacitySize=10, CycleCapacityRemain=99, CycleCapacityUsed=0),
        _pack(CycleCapacitySize=10, CycleCapacityRemain=-5, CycleCapacityUsed=0),
        _pack(CycleCapacitySize=10, CycleCapacityRemain=8, CycleCapacityUsed=9),
    )
    out = fn(data, now=NOW, soon_seconds=0)
    # 10（>size 钳到 size）+ 0（负值钳 0）+ 1（used=9 反推 remain=size-used）
    assert out["remain"] == 11
    assert out["expiring"] == 0


def test_v3_summarize_falls_back_to_capacity_remaiden():
    fn = getattr(ut, "summarize_user_resource", None)
    assert fn is not None
    data = _raw(_pack(CapacitySize=10, CapacityRemain=7, CapacityUsed=0))
    assert fn(data, now=NOW, soon_seconds=0)["remain"] == 7


# ---- V4-V6：详细查询 + soft_rate 有界重试（不伪造 0） ----

def test_v4_detailed_query_returns_aggregated_shape():
    tasks = ut.UpstreamTasks(relay.FakeTransport([_ok(_raw(
        _pack(CycleCapacitySize=100, CycleCapacityRemain=42)))]),
        now_fn=lambda: NOW)
    fn = getattr(tasks, "get_user_resource_detailed", None)
    assert fn is not None, "UpstreamTasks 缺 get_user_resource_detailed"
    out = fn(_acct(), soon_seconds=0)
    assert out == {"remain": 42, "expiring": 0, "stable": 42}


def test_v5_soft_rate_retries_once_then_succeeds():
    tasks = ut.UpstreamTasks(relay.FakeTransport([
        relay.Response(429, b'{"error_msg":"Too Many Requests"}'),
        _ok(_raw(_pack(CycleCapacitySize=100, CycleCapacityRemain=17))),
    ]), now_fn=lambda: NOW)
    sleeps: list[float] = []
    out = tasks.get_user_resource_detailed(
        _acct(), soon_seconds=0, sleep_fn=sleeps.append)
    assert out["remain"] == 17
    assert len(sleeps) == 1 and 0 < sleeps[0] <= 5


def test_v6_persistent_soft_rate_still_fails():
    tasks = ut.UpstreamTasks(relay.FakeTransport([
        relay.Response(429, b'{"error_msg":"Too Many Requests"}'),
        relay.Response(429, b'{"error_msg":"Too Many Requests"}'),
    ]), now_fn=lambda: NOW)
    with pytest.raises(Exception) as ei:
        tasks.get_user_resource_detailed(_acct(), soon_seconds=0, sleep_fn=lambda _: None)
    assert "soft_rate" in str(ei.value)


# ---- V7-V8：CheckinRunner 优先详细口径，保留旧替身兼容 ----

class _Pool:
    def __init__(self):
        self.rows = {"u1": {"uid": "u1", "nickname": "n", "disabled": False}}
        self.credits = None

    def list_status(self):
        return list(self.rows.values())

    def auth_by_uid(self, uid):
        return _acct(uid)

    def reenable_if_credits(self, uid, remain):
        pass

    def set_credits_detailed(self, uid, remain, expiring):
        self.credits = (uid, remain, expiring)

    def note_refresh_ok(self, uid):
        pass

    def note_refresh_fail(self, uid, err):
        pass


class _DetailedUpstream:
    def daily_checkin(self, a):
        raise RuntimeError("failed to checkin: 已签到")

    def get_user_resource(self, a):
        return {"remain": 0, "expiring": 0}

    def get_user_resource_detailed(self, a, soon_seconds=0):
        return {"remain": 1868, "expiring": 320, "stable": 1548}

    def is_already_checkin(self, err):
        return "已签到" in str(err)

    def checkin_activity_status(self, a):
        return {"active": False}


def test_v7_checkin_runner_prefers_detailed_resource():
    pool = _Pool()
    runner = checkin_mod.CheckinRunner(
        pool=pool, upstream=_DetailedUpstream(), refresh=lambda a: None,
        clock=lambda: NOW)
    out = runner.run_all()
    assert out[0].status == checkin_mod.ALREADY
    assert out[0].credits == 1868
    assert pool.credits == ("u1", 1868, 320)


def test_v8_checkin_runner_keeps_legacy_fake_compat():
    class Legacy(_DetailedUpstream):
        get_user_resource_detailed = None

    pool = _Pool()
    runner = checkin_mod.CheckinRunner(
        pool=pool, upstream=Legacy(), refresh=lambda a: None, clock=lambda: NOW)
    out = runner.run_all()
    assert out[0].credits == 0
    assert pool.credits == ("u1", 0, 0)


# ---- V9：生产 expiring_soon=168h 接线 ----

def test_v9_production_overrides_wires_expiring_window():
    from python_migration.unified_api import prod_server
    root = str(ut.__file__).split("python_migration", 1)[0]
    overrides = prod_server.production_overrides(root, relay.FakeTransport())
    assert overrides.get("expiring_soon_seconds") == 168 * 3600


def test_v10_list_status_exposes_credits_expiring():
    """面板 /quota 的 workbuddy 临期标注依赖 status 投影透出真实分桶。"""
    from python_migration.unified_api import pool as pool_mod
    p = pool_mod.Pool()
    p.by_uid["u1"] = pool_mod.Entry(uid="u1", credits=100, credits_expiring=32)
    assert p.list_status()[0]["credits_expiring"] == 32


# ---- V11-V14：签到结果与积分查询解耦（参考 workbuddy-manager 正确口径） ----
# 参考实现 server/routers/accounts.py:1578-1605：签到先落库（code in (0,10001)），
# 随后积分查询独立进行；查询失败仅 credits=None，不回写签到成功状态。
# 我们的缺陷：CheckinRunner 在余额异常分支 oc.status = FAIL，把已签改判失败。

def _resource_failing_runner(signin_behavior, *, pool=None):
    class U(_DetailedUpstream):
        def daily_checkin(self, a):
            return signin_behavior(self)

        def get_user_resource_detailed(self, a, soon_seconds=0):
            raise RuntimeError("resource: status=429 kind=soft_rate msg=Too Many Requests")

    p = pool or _Pool()
    runner = checkin_mod.CheckinRunner(
        pool=p, upstream=U(), refresh=lambda a: None, clock=lambda: NOW)
    return p, runner


def test_v11_checkin_ok_stays_ok_when_resource_query_fails():
    """签到成功 + 余额查询失败 → 仍 OK；credits=None；号池不写伪造 0。"""
    p, runner = _resource_failing_runner(lambda _u: None)
    out = runner.run_all()
    assert out[0].status == checkin_mod.OK, "余额失败不该把已成功的签到改判 fail"
    assert out[0].credits is None
    assert p.credits is None, "余额失败不得写号池 0"
    assert "soft_rate" in out[0].detail, "失败原因需留痕供排障"


def test_v12_already_checkin_stays_already_when_resource_query_fails():
    """截图「失败 1」根因：已签（already）+ 余额 429 → 必须仍为 already。"""
    def _already(_u):
        raise RuntimeError("failed to checkin: 今天已签到")

    p, runner = _resource_failing_runner(_already)
    out = runner.run_all()
    assert out[0].status == checkin_mod.ALREADY
    assert out[0].credits is None
    assert p.credits is None
    # F3：ALREADY 幂等成功不填 detail；余额查询失败只留 _log，不污染落盘 detail
    # （checkin.py 模块契约「IsAlreadyCheckin → already（幂等，不填 detail）」）。
    assert out[0].detail == "", \
        f"已签 outcome 的 detail 必须为空，实得 {out[0].detail!r}"


def test_v13_checkin_fail_with_resource_fail_keeps_fail_and_joins_detail():
    """签到本身失败 + 余额失败 → 仍 FAIL，双 detail 拼接（保留既有判据）。"""
    def _boom(_u):
        raise RuntimeError("签到失败: boom")

    p, runner = _resource_failing_runner(_boom)
    out = runner.run_all()
    assert out[0].status == checkin_mod.FAIL
    assert "签到失败: boom" in out[0].detail
    assert "resource: status=429" in out[0].detail


def test_v14_unrecognized_envelope_does_not_become_fake_zero():
    """参考实现 fetch_credits：响应结构无法识别返回 None，不显示 0。"""
    tasks = ut.UpstreamTasks(
        relay.FakeTransport([_ok({"Response": {"Data": {}}})]), now_fn=lambda: NOW)
    with pytest.raises(Exception) as ei:
        tasks.get_user_resource_detailed(
            _acct(), soon_seconds=0, sleep_fn=lambda _: None)
    assert "结构无法识别" in str(ei.value)
