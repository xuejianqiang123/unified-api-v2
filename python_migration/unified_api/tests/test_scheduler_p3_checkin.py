"""步骤 3 判据：P3 签到链（scheduler/checkin.py = Go CheckinAll 同构）。

FakeUpstream 场景矩阵（计划步骤 3 验证项）：
disabled→skipped / no credentials→skipped / global（只刷新不签）→refresh 失败但 token 有效继续
→refresh 失败且 token 过期 fail / already 幂等（无 detail）/ ok+余额解冻记账
→resource 失败 joinDetail 双 detail / ExtraCheckins 失败不影响主链与落盘；
OnCheckinDone 恰好一次。

🔴 失效点注入：already 误判 fail → 红；OnCheckinDone 漏调 → 红。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from python_migration.unified_api.scheduler.checkin import (
    ALREADY,
    CHECKIN_REFRESH_SKEW,
    FAIL,
    OK,
    SKIPPED,
    BusyError,
    CheckinOutcome,
    CheckinRunner,
    join_detail,
    warn_checkin_activity,
)

_CST = timezone(timedelta(hours=8))
_NOW = datetime(2026, 12, 5, 9, 0, 0, tzinfo=_CST)
_FUTURE = int(_NOW.timestamp()) + 86400 * 30   # 有效 token
_PAST = int(_NOW.timestamp()) - 3600           # 过期 token


class _Auth:
    def __init__(self, uid="u1", refresh_token="rt", expires_at=_FUTURE, is_global=False):
        self.uid = uid
        self.refresh_token = refresh_token
        self.expires_at = expires_at
        self.is_global = is_global
        self.saved = 0
        self.backfilled = 0

    def save_atomic(self):
        self.saved += 1

    def backfill_realm(self):
        self.backfilled += 1


class _Pool:
    def __init__(self):
        self._status = {}
        self._auth = {}
        self.calls = []

    def add(self, uid, *, disabled=False, auth=None, nickname=""):
        self._status[uid] = {"uid": uid, "nickname": nickname, "disabled": disabled}
        if auth is not None:
            self._auth[uid] = auth

    def list_status(self):
        return list(self._status.values())

    def auth_by_uid(self, uid):
        return self._auth.get(uid)

    def note_session_dead(self, uid):
        self.calls.append(("note_session_dead", uid))
        return False

    def note_refresh_ok(self, uid):
        self.calls.append(("note_refresh_ok", uid))

    def note_refresh_fail(self, uid, err):
        self.calls.append(("note_refresh_fail", uid, err))

    def reenable_if_credits(self, uid, remain):
        self.calls.append(("reenable_if_credits", uid, remain))

    def set_credits_detailed(self, uid, remain, expiring):
        self.calls.append(("set_credits_detailed", uid, remain, expiring))


class _Upstream:
    """FakeUpstream：各方法行为由场景注入。"""

    def __init__(self):
        self.checkin_behavior = None   # None=成功；Exception=抛；callable(a)
        self.resource_behavior = None  # None={"remain":100,"expiring":0}；Exception=抛
        self.activity = {"active": True}
        self.calls = []

    def daily_checkin(self, a):
        self.calls.append(("daily_checkin", a.uid))
        b = self.checkin_behavior
        if isinstance(b, Exception):
            raise b
        if callable(b):
            return b(a)
        return None

    def get_user_resource(self, a):
        self.calls.append(("get_user_resource", a.uid))
        b = self.resource_behavior
        if isinstance(b, Exception):
            raise b
        if isinstance(b, dict):
            return b
        if callable(b):
            return b(a)
        return {"remain": 100, "expiring": 0}

    def checkin_activity_status(self, a):
        self.calls.append(("checkin_activity_status", a.uid))
        return self.activity


class _Refresh:
    def __init__(self, behavior=None):
        self.behavior = behavior  # None=成功；Exception=抛
        self.calls = []

    def __call__(self, a):
        self.calls.append(a.uid)
        if isinstance(self.behavior, Exception):
            raise self.behavior


def _runner(pool, upstream, refresh=None, extras=None, on_done=None, logs=None):
    return CheckinRunner(
        pool=pool, upstream=upstream,
        refresh=refresh or _Refresh(),
        extras=extras, on_checkin_done=on_done,
        log=(logs.append if logs is not None else None),
        clock=lambda: _NOW,
    )


# ---- 场景矩阵 ----

def test_disabled_and_no_credentials_are_skipped():
    p, u = _Pool(), _Upstream()
    p.add("u-dis", disabled=True, auth=_Auth("u-dis"))
    p.add("u-nocred", auth=_Auth("u-nocred", refresh_token=""))
    r = _runner(p, u).run_all()
    assert [o.status for o in r] == [SKIPPED, SKIPPED]
    assert r[0].detail == "disabled"
    assert r[1].detail == "no credentials"
    # 未发起任何「签到写」上游调用（warn_checkin_activity 的只读探测除外）
    assert [c for c in u.calls if c[0] != "checkin_activity_status"] == []


def test_global_refreshes_but_never_signs():
    p, u = _Pool(), _Upstream()
    # token 临近过期（NeedsRefresh(600) 真）→ 触发刷新；但 global 永不签到
    a = _Auth("u-g", is_global=True, expires_at=int(_NOW.timestamp()) + 100)
    p.add("u-g", auth=a)
    rf = _Refresh()
    r = _runner(p, u, refresh=rf).run_all()
    assert r[0].status == SKIPPED and r[0].detail == "global"
    assert rf.calls == ["u-g"]        # 只刷新
    assert ("daily_checkin", "u-g") not in u.calls  # 不签


def test_refresh_fail_but_token_valid_continues():
    p, u = _Pool(), _Upstream()
    p.add("u1", auth=_Auth("u1", expires_at=_NOW.timestamp() + 100))  # 临近过期但未过期
    rf = _Refresh(behavior=RuntimeError("refresh boom"))
    logs = []
    r = _runner(p, u, refresh=rf, logs=logs).run_all()
    assert r[0].status == OK          # 刷新失败但 token 有效 → 照常签
    assert ("note_refresh_fail", "u1", "refresh boom") in p.calls
    assert ("daily_checkin", "u1") in u.calls


def test_refresh_fail_and_token_expired_fails():
    p, u = _Pool(), _Upstream()
    p.add("u1", auth=_Auth("u1", expires_at=_PAST))  # 已过期
    rf = _Refresh(behavior=RuntimeError("refresh boom"))
    r = _runner(p, u, refresh=rf).run_all()
    assert r[0].status == FAIL
    assert r[0].detail.startswith("refresh: ")
    assert ("daily_checkin", "u1") not in u.calls  # 不白跑签到


def test_already_is_idempotent_without_detail():
    p, u = _Pool(), _Upstream()
    p.add("u1", auth=_Auth("u1"))
    u.checkin_behavior = RuntimeError("今天已签到")  # 由 is_already_checkin 判定
    u.is_already_checkin = lambda e: True
    r = _runner(p, u).run_all()
    assert r[0].status == ALREADY
    assert r[0].detail == ""           # 幂等成功不填 detail（🔴：误判 fail → 红）
    assert r[0].credits == 100         # 余额照查照记


def test_ok_unlocks_credits_and_records():
    p, u = _Pool(), _Upstream()
    p.add("u1", auth=_Auth("u1"))
    u.resource_behavior = {"remain": 1453, "expiring": 200}
    r = _runner(p, u).run_all()
    assert r[0].status == OK and r[0].credits == 1453
    assert ("reenable_if_credits", "u1", 1453) in p.calls
    assert ("set_credits_detailed", "u1", 1453, 200) in p.calls


def test_resource_fail_joins_detail():
    p, u = _Pool(), _Upstream()
    p.add("u1", auth=_Auth("u1"))
    u.checkin_behavior = RuntimeError("签到失败: boom")
    u.is_already_checkin = lambda e: False
    u.resource_behavior = RuntimeError("resource down")
    r = _runner(p, u).run_all()
    assert r[0].status == FAIL
    assert "签到失败: boom" in r[0].detail
    assert "resource: resource down" in r[0].detail   # 双 detail 拼接（joinDetail）
    assert ";" in r[0].detail


def test_extras_failure_does_not_break_main_chain_or_persist():
    p, u = _Pool(), _Upstream()
    p.add("u1", auth=_Auth("u1"))
    done = []

    def _bad_extra():
        raise RuntimeError("extra boom")

    def _good_extra():
        return [CheckinOutcome(uid="codearts:x", status=OK)]

    logs = []
    r = _runner(p, u, extras=[_bad_extra, _good_extra],
                on_done=lambda out, s, f: done.append((out, s, f)), logs=logs).run_all()
    assert r[0].status == OK                       # 主链不受影响
    assert any(o.uid == "codearts:x" for o in r)   # 好的 extra 照收
    assert len(done) == 1                          # OnCheckinDone 恰好一次
    assert done[0][0] is r or len(done[0][0]) == len(r)
    assert any("extra checkin failed" in m for m in logs)


def test_on_checkin_done_called_exactly_once():
    p, u = _Pool(), _Upstream()
    p.add("u1", auth=_Auth("u1"))
    done = []
    _runner(p, u, on_done=lambda out, s, f: done.append((out, s, f))).run_all()
    assert len(done) == 1                          # 🔴：漏调/多调 → 红
    out, started, finished = done[0]
    assert started == _NOW and finished == _NOW
    assert [o.uid for o in out] == ["u1"]


def test_concurrent_run_all_raises_busy():
    p, u = _Pool(), _Upstream()
    p.add("u1", auth=_Auth("u1"))
    r = _runner(p, u)
    r._lock.acquire()
    try:
        with pytest.raises(BusyError):
            r.run_all()
    finally:
        r._lock.release()


# ---- 工具 ----

def test_join_detail_preserves_both_segments():
    assert join_detail("", "a") == "a"
    assert join_detail("a", "b") == "a; b"
    assert join_detail("签到失败: boom", "resource: down") == "签到失败: boom; resource: down"


def test_warn_checkin_activity_reads_only_once_and_warns():
    p, u = _Pool(), _Upstream()
    p.add("u1", auth=_Auth("u1"))
    u.activity = {"active": False}
    logs = []
    warn_checkin_activity(p.list_status(), u, p, log=logs.append)
    assert u.calls == [("checkin_activity_status", "u1")]
    assert any("签到活动已结束" in m for m in logs)
