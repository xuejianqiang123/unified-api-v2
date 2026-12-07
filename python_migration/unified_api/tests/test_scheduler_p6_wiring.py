"""P6 生产装配冒烟测试（Validation-First：先红后绿 + 变异反证）。

判据清单（计划步骤 5，🔴 为失效点注入判红项）：
  1. 六 kind handler 全注册（🔴 缺 kind 注册 → Runs()[kind] 缺失判红）
  2. spec 与 config 真值一致（🔴 读默认不读 config → checkin_hours 断言判红）
  3. map_trigger："scheduled"→"schedule"（台账 trigger 保真 Go triggerSchedule）
  4. BusyError 空 tally（total=0/fail=0、不排不耗重试——「撞车不是失败」）
  5. all_failed→PlanRetry + Go 两条 WARN 文案逐字（含 15:04 时刻与当日次数）
  6. go_duration_ms 格式表（Go Duration.String：Round(ms) 半数远离零 + 尾零裁剪）
  7. travel 账号间 gap（accountGap：仅定时批加抖动）与中断（interrupted 不判全灭）
  8. activity 账号内 gap（activityReportGap 1500ms）与 ActivityInterrupted
  9. codearts 双记录（Go main.go 闭包 quirk：单记录 inactive→fail）+ 当日守卫 + realm 映射
 10. doubao row_fn 逐号流水行（🔴 去 row_fn 判红；skipped→error 映射）
 11. DayGate 共用路径（默认 state dir 与 wb2a 脚本同处）+ 跨实例 mark/attempted
 12. D2：doubao_log.records 真读（🔴 无读者判红）+ workbuddy.next 接真值
 13. /status task_ledger 形状（Run 键序锚定；None 不写键）
 14. CheckinScheduleView 契约（checkin_schedule 三元组 + Go time.Time 零值语义）
 15. 调度线程生命周期（start→alive→stop→join 干净，next_wake 合理）
 16. scripts/sched_run.py --dry-run（exit 0、不 dispatch、不改 checkin.json）
 17. prod_server 挂载冒烟（app.state.scheduler + /status task_ledger + checkin router
     schedule/doubao_log 穿线 + 停机 stop()；🔴 线程 patch 挡真启——真启会整点真实
     打上游，生命周期判据归 15）
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from python_migration.unified_api import auth as auth_mod
from python_migration.unified_api import config as config_mod
from python_migration.unified_api import prod_config, status_view, taskledger
from python_migration.unified_api.scheduler import checkin_history, core, doubao_checkin, scripts
from python_migration.unified_api.scheduler.activity import ActivityInterrupted, ActivityRunner
from python_migration.unified_api.scheduler.codearts_checkin import ClaimKind, ClaimResult
from python_migration.unified_api.scheduler.jitter import KINDS
from python_migration.unified_api.scheduler.travel import TravelOutcome
from python_migration.unified_api.scheduler import wiring

CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 5, 10, 0, 0, tzinfo=CST)


class FakeClock:
    def __init__(self, start: datetime = NOW) -> None:
        self.t = start

    def now(self) -> datetime:
        return self.t


class FakePool:
    """账号池替身：只实现 wiring/runner 碰到的面（与 Go Pool 方法面同名）。"""

    def __init__(self, rows):
        self.rows = list(rows)
        self.calls = []
        self.saves = 0

    def list_status(self):
        return [dict(r) for r in self.rows]

    def note_session_dead(self, uid):
        self.calls.append(("dead", uid))
        return False

    def clear_session_dead(self, uid):
        self.calls.append(("clear", uid))

    def note_refresh_ok(self, uid):
        self.calls.append(("refresh_ok", uid))

    def note_refresh_fail(self, uid, err):
        self.calls.append(("refresh_fail", uid, err))

    def reenable_if_credits(self, uid, remain):
        self.calls.append(("reenable", uid, remain))

    def set_credits_detailed(self, uid, remain, expiring):
        self.calls.append(("credits", uid, remain, expiring))

    def save(self, *, forced=False):
        self.saves += 1


class FakeUpstream:
    """UpstreamTasks 替身：checkin 成功链 + activity/travel 全失败静默面。"""

    def __init__(self):
        self.checkin_calls = []
        self.report_calls = []
        self.checkin_error = None

    def daily_checkin(self, a):
        if self.checkin_error is not None:
            raise self.checkin_error
        self.checkin_calls.append(getattr(a, "uid", ""))

    def get_user_resource(self, a):
        return {"remain": 10, "expiring": 0}

    def checkin_activity_status(self, a):
        return {"active": False}

    def is_already_checkin(self, err):
        return False

    def report_chat_activity(self, a, cid, rid=""):
        self.report_calls.append((getattr(a, "uid", ""), cid, rid))

    def growth_streak(self, a):
        raise RuntimeError("no streak")

    def buddy_info(self, a):
        raise RuntimeError("no buddy")

    def claim_gift(self, a):
        raise RuntimeError("no gift")

    def claim_compensation(self, a):
        raise RuntimeError("no comp")

    def growth_reward_state(self, a):
        raise RuntimeError("no state")


def _auth(uid="u1", realm="cn", refresh="rt", access="at"):
    return auth_mod.Auth(uid=uid, realm=realm, domain="www.codebuddy.cn",
                         access_token=access, refresh_token=refresh,
                         expires_at=2_000_000_000)


def _build(tmp_path=None, config_raw=None, rows=(), auths=None, upstream=None, **kw):
    """装配入口：默认封死豆包账号（防误读真实 doubao2api/accounts.json）。

    账本路径必须恒隔离（2026-12-06 泄漏教训）：裸 _build() 曾缺省落真实
    data/checkin.json，dispatch 的 on_checkin_done 把测试假行写进生产账本
    （当日污染 44 行）。无 tmp_path 时用一次性临时目录顶上。
    """
    kw.setdefault("doubao_accounts_fn", lambda: [])
    kw.setdefault("transport", None)
    kw.setdefault("upstream", upstream or FakeUpstream())
    base = Path(tmp_path) if tmp_path is not None else Path(
        tempfile.mkdtemp(prefix="sched-test-"))
    kw.setdefault("repo_root", str(base))
    kw.setdefault("checkin_history_path", str(base / "data" / "checkin.json"))
    return wiring.build_scheduler(
        config_raw if config_raw is not None else {},
        pool=kw.pop("pool", FakePool(rows)), auths_by_uid=dict(auths or {}), **kw)


def _rows(n, *, uid_prefix="u", realm="cn", **extra):
    out = []
    for i in range(1, n + 1):
        r = {"uid": f"{uid_prefix}{i}", "nickname": f"n{i}", "realm": realm, "disabled": False}
        r.update(extra)
        out.append(r)
    return out


def test_build_helper_ledger_never_targets_real_checkin_json(monkeypatch):
    """隔离回归判据（2026-12-06 泄漏修复）：裸 _build() 的批记录账本路径绝不指向
    真实 data/checkin.json。判据可红：撤销 _build 的路径隔离后本测试必失败。"""
    real = (Path(scripts.repo_root()) / "data" / "checkin.json").resolve()
    seen: list = []
    orig = checkin_history.CheckinHistoryStore

    def _spy(path):
        seen.append(Path(str(path)))
        return orig(path)

    monkeypatch.setattr(checkin_history, "CheckinHistoryStore", _spy)
    _build()
    assert seen, "build_scheduler 必须构造批记录账本"
    assert seen[0].resolve() != real, f"账本路径泄漏到真实文件: {seen[0]}"


def test_build_scheduler_from_disk_reads_real_state_json_pool(tmp_path):
    """回归判据（2026-12-06 cutover 实况暴露）：磁盘装配的账号池必须真读 data/state.json。

    Pool 缺省 fs=FakeFS（内存盘）→ load() 静默空载 → 池签到 total=0 空转
    （CLI sched_run.py 与 8900 生产装配在 pool fs 上分叉）。
    🔴 失效注入：build_scheduler_from_disk 去掉 fs=OsFS → list_status 空 → 红。
    """
    (tmp_path / "data").mkdir()
    (tmp_path / "config.json").write_text(json.dumps({"schedule": {}}), encoding="utf-8")
    (tmp_path / "data" / "state.json").write_text(
        json.dumps({"accounts": {"u-1": {"credits": 10}, "u-2": {"credits": 20}}}),
        encoding="utf-8")
    sch = wiring.build_scheduler_from_disk(repo_root=str(tmp_path))
    uids = sorted(x["uid"] for x in sch.runners["checkin"]._pool.list_status())
    assert uids == ["u-1", "u-2"], f"🔴 磁盘池空载（FakeFS 缺省）: {uids}"


def test_build_scheduler_from_disk_loads_auths_for_pool_chain(tmp_path):
    """回归判据（2026-12-06 cutover 实况暴露）：磁盘装配的凭证表必须真读 auths/*.json。

    曾调用不存在的 auth_mod.load_auth → AttributeError 被裸 except 静默吞 →
    auths_by_uid 恒空 → 池签到全员 "no credentials" 空转（假象：链路全绿但零签）。
    🔴 失效注入：改回不存在的 load_auth 调用 → auth_by_uid None → 红。
    """
    (tmp_path / "data").mkdir()
    (tmp_path / "auths").mkdir()
    (tmp_path / "config.json").write_text(json.dumps({"schedule": {}}), encoding="utf-8")
    (tmp_path / "data" / "state.json").write_text(
        json.dumps({"accounts": {"u-1": {"credits": 10}}}), encoding="utf-8")
    (tmp_path / "auths" / "workbuddy-u-1.json").write_text(
        json.dumps({"uid": "u-1", "accessToken": "at-1", "refreshToken": "rt-1",
                    "expiresAt": 2000000000, "realm": "cn"}),
        encoding="utf-8")
    sch = wiring.build_scheduler_from_disk(repo_root=str(tmp_path))
    a = sch.runners["checkin"]._pool.auth_by_uid("u-1")
    assert a is not None and a.refresh_token == "rt-1", f"🔴 凭证表空载: {a}"


# ---- 1. 六 kind handler 全注册 ----

def test_all_six_kinds_registered_and_recorded(tmp_path):
    logs = []
    sch = _build(tmp_path, script_runner=lambda argv, cwd, timeout: (0, ""), log=logs.append)
    assert set(sch.runners) >= {"checkin", "travel", "activity", "keepalive"}
    for kind in KINDS:
        sch.dispatch(kind, trigger="manual")
        assert kind in sch.ledger.Runs(), f"handler 未注册或未记台账: {kind}"
    assert set(sch.ledger.Runs()) == set(KINDS)


# ---- 2. spec 真值 ----

def test_spec_reads_config_not_defaults():
    sch = _build(config_raw={"schedule": {"checkin_hours": [7]}})
    assert sch.spec.hours["checkin"] == (7,), "🔴 schedule 键未读 config.json（读了默认 (9, 21)）"


def test_spec_matches_real_config_json():
    raw = json.loads((Path(scripts.repo_root()) / "config.json").read_bytes())
    sch = _build(config_raw=raw)
    sched = config_mod.schedule_from_json(raw.get("schedule"))
    config_mod.normalize(sched)
    for kind in KINDS:
        assert sch.spec.hours[kind] == tuple(getattr(sched, f"{kind}_hours"))
        assert sch.spec.enabled[kind] == getattr(sched, f"{kind}_enabled")
    assert sch.spec.retry_delay_minutes == sched.retry_delay_minutes
    assert sch.spec.retry_max_per_day == sched.retry_max_per_day


# ---- 3. map_trigger ----

def test_map_trigger_schedule_alias():
    assert wiring.map_trigger("scheduled") == "schedule"
    assert wiring.map_trigger("retry") == "retry"
    assert wiring.map_trigger("manual") == "manual"
    sch = _build()
    sch.dispatch("checkin", trigger="scheduled")
    assert sch.ledger.Runs()["checkin"].trigger == "schedule"


# ---- 4. BusyError 空 tally ----

def test_checkin_busy_records_empty_tally_no_retry():
    sch = _build()
    sch.runners["checkin"]._lock.acquire()
    try:
        sch.dispatch("checkin", trigger="scheduled")
    finally:
        sch.runners["checkin"]._lock.release()
    r = sch.ledger.Runs()["checkin"]
    assert (r.total, r.fail, r.all_failed) == (0, 0, False)  # 撞车不是失败
    assert sch.ledger.RetryStates() == {} or sch.ledger.RetryStates().get("checkin") is None


# ---- 5. all_failed → PlanRetry + WARN 文案 ----

def test_all_failed_arms_retry_and_warns_verbatim():
    logs = []
    up = FakeUpstream()
    up.checkin_error = RuntimeError("boom")
    sch = _build(config_raw={"schedule": {"retry_delay_minutes": 5, "retry_max_per_day": 1}},
                 rows=_rows(1), auths={"u1": _auth()}, upstream=up, log=logs.append)
    sch.dispatch("checkin", trigger="scheduled")
    r = sch.ledger.Runs()["checkin"]
    assert (r.total, r.fail, r.ok, r.already) == (1, 1, 0, 0) and r.all_failed is True
    st = sch.ledger.RetryStates()["checkin"]
    assert st.used == 1 and st.next is not None
    at = st.next.astimezone(CST).strftime("%H:%M")
    assert (f"WARN: checkin 本轮全灭（fail=1 ok=0 already=0）—— {at} 自动重试"
            "（当日第 1 次，schedule.retry_delay_minutes）") in logs
    # 人工触发不排重试（Go triggerManual 早退）
    sch.run_manual("checkin")
    assert sch.ledger.RetryStates()["checkin"].used == 1


def test_all_failed_without_retry_warns_reason():
    logs = []
    up = FakeUpstream()
    up.checkin_error = RuntimeError("boom")
    sch = _build(config_raw={"schedule": {"retry_delay_minutes": 0, "retry_max_per_day": 1}},
                 rows=_rows(1), auths={"u1": _auth()}, upstream=up, log=logs.append)
    sch.dispatch("checkin", trigger="scheduled")
    assert ("WARN: checkin 本轮全灭（fail=1）但未安排重试：disabled"
            "（schedule.retry_delay_minutes / schedule.retry_max_per_day）") in logs


# ---- 6. go_duration_ms 格式表 ----

def test_go_duration_ms_table():
    cases = [
        (timedelta(0), "0s"),
        (timedelta(microseconds=500), "1ms"),
        (timedelta(microseconds=1500), "2ms"),
        (timedelta(milliseconds=250), "250ms"),
        (timedelta(milliseconds=1500), "1.5s"),
        (timedelta(milliseconds=1234, microseconds=500), "1.235s"),  # 1234.5ms 半数远离零
        (timedelta(seconds=61.5), "1m1.5s"),
        (timedelta(minutes=2), "2m0s"),
        (timedelta(hours=1), "1h0m0s"),
    ]
    for delta, want in cases:
        assert wiring.go_duration_ms(delta) == want, f"{delta} → {want}"


# ---- 7. travel 账号间 gap 与中断 ----

def _travel_sch(tmp_path, sleeps, n=3, **cfg_extra):
    schedule = {"account_delay_min_seconds": 2, "account_delay_max_seconds": 2,
                "travel_hours": [9]}
    schedule.update(cfg_extra.pop("schedule", {}))
    sch = _build(tmp_path, config_raw={"schedule": schedule}, rows=_rows(n),
                 auths={f"u{i}": _auth(f"u{i}") for i in range(1, n + 1)},
                 sleep=lambda s: sleeps.append(s) or False, **cfg_extra)
    sch.runners["travel"].run_one = lambda a: TravelOutcome.OK
    return sch


def test_travel_account_gap_only_scheduled(tmp_path):
    sleeps = []
    sch = _travel_sch(tmp_path, sleeps)
    sch.run_batch(["travel"])  # 定时批：0.8s 基数 + rand(2,2)
    assert sleeps == [2.8, 2.8]
    assert sch.ledger.Runs()["travel"].ok == 3
    sleeps.clear()
    sch.run_manual("travel")  # 人工：纯基数，无抖动
    assert sleeps == [0.8, 0.8]


def test_travel_interrupt_marks_partial_and_no_retry(tmp_path):
    sleeps = []
    sch = _travel_sch(tmp_path, sleeps, n=3)
    sch.runners["travel"].run_one = lambda a: TravelOutcome.FAILED
    sch._sleep = lambda s: sleeps.append(s) or True  # 首个 gap 即被打断
    sch.run_batch(["travel"])
    r = sch.ledger.Runs()["travel"]
    assert (r.total, r.fail) == (1, 1)
    assert r.note == "interrupted" and r.all_failed is False  # 部分计数不判全灭
    assert sch.ledger.RetryStates() == {}


# ---- 8. activity 账号内 gap 与中断 ----

def test_activity_report_gap_and_account_gap(tmp_path):
    sleeps = []
    up = FakeUpstream()
    sch = _build(tmp_path, config_raw={"schedule": {"activity_report_count": 3,
                                                    "activity_hours": [10]}},
                 rows=_rows(2), auths={"u1": _auth("u1"), "u2": _auth("u2")},
                 upstream=up, sleep=lambda s: sleeps.append(s) or False)
    sch.runners["activity"].report = (
        lambda a, now_ms_fn=None, gap_fn=None: _gap_report(a, gap_fn, sleeps))
    sch.run_batch(["activity"])
    # 逐号 3 条（2 个账号内 gap）+ 账号间 0.8s 限速
    assert sleeps == [1.5, 1.5, 0.8, 1.5, 1.5]
    assert sch.ledger.Runs()["activity"].ok == 2


def _gap_report(a, gap_fn, sleeps):
    """替身 report：发 2 次 gap，gap_fn 取 False 时按 ActivityInterrupted 语义抛出。"""
    for _ in range(2):
        if gap_fn is not None and not gap_fn():
            raise ActivityInterrupted()
    return True


def test_activity_gap_interrupt_marks_interrupted(tmp_path):
    sch = _build(tmp_path, config_raw={"schedule": {"activity_report_count": 3,
                                                    "activity_hours": [10]}},
                 rows=_rows(2), auths={"u1": _auth("u1"), "u2": _auth("u2")},
                 sleep=lambda s: True)  # 任何 sleep 立即打断
    sch.run_batch(["activity"])
    r = sch.ledger.Runs()["activity"]
    assert r.note == "interrupted" and r.all_failed is False
    assert sch.ledger.RetryStates() == {}


def test_activity_report_gap_fn_semantics():
    up = FakeUpstream()
    runner = ActivityRunner(up, core.Scheduler(), report_count=3)
    calls = []
    try:
        runner.report(_auth(), now_ms_fn=lambda: 1_700_000_000_000,
                      gap_fn=lambda: calls.append(1) or False)
        raise AssertionError("gap_fn False 应抛 ActivityInterrupted")
    except ActivityInterrupted:
        pass
    assert len(calls) == 1  # 第 1 条后即断，不续发
    assert len(up.report_calls) == 1


# ---- 9. codearts 双记录 + realm 映射 + 当日守卫 ----

def test_codearts_double_record_and_guard(tmp_path):
    claims = []
    store = checkin_history.CheckinHistoryStore(str(tmp_path / "data" / "checkin.json"))
    up = FakeUpstream()
    sch = _build(tmp_path, rows=_rows(1), auths={"u1": _auth("u1")}, upstream=up,
                 checkin_store=store,
                 codearts_cred_fn=lambda: {"name": "ca1"},
                 codearts_checkin_fn=lambda: claims.append(1) or ClaimResult(
                     ClaimKind.CLAIMED, 5, ""))
    sch.run_manual("checkin")
    recs = store.snapshot()
    assert len(recs) == 2  # 先单记录（extras 内）后批记录（on_checkin_done）
    # 时间戳口径回归（2026-12-06 Z-quirk 修复）：批记录与 extras 单记录同用 sch.now
    # （_CST 带时区）；批记录不得再走 naive→UTC 贴 Z——面板按本地渲染即 +8h 错位。
    for _r in recs:
        assert _r["started_at"].endswith("+08:00"), _r["started_at"]
        assert _r["finished_at"].endswith("+08:00"), _r["finished_at"]
    single, batch = recs
    assert (single["total"], single["ok"], single["skipped"]) == (1, 1, 0)
    row = single["results"][0]
    assert list(row.keys()) == ["uid", "nickname", "status", "credits", "provider"]
    assert row == {"uid": "codearts:ca1", "nickname": "ca1", "status": "ok",
                   "credits": 5, "provider": "codearts"}
    assert batch["total"] == 2  # u1 + codearts 同批
    wb_row, ca_row = batch["results"]
    assert list(wb_row.keys()) == ["uid", "nickname", "realm", "status", "credits"]
    assert wb_row["realm"] == "cn" and wb_row["status"] == "ok" and wb_row["credits"] == 10
    assert list(ca_row.keys()) == ["uid", "nickname", "status", "credits"]
    assert ca_row["uid"] == "codearts:ca1" and "provider" not in ca_row
    # 第二轮：codeArtsSignedToday 守卫命中 → 不打上游、不加单记录
    sch.run_manual("checkin")
    assert len(claims) == 1
    recs2 = store.snapshot()
    singles = [r for r in recs2 if r["total"] == 1]
    assert len(singles) == 1
    assert len(recs2) == 3  # 单 + 批 + 批（守卫 skip 的批）


def test_codearts_single_record_fail_quirk(tmp_path):
    """Go quirk 保真：单记录 inactive→fail（批记录才 skipped）。"""
    store = checkin_history.CheckinHistoryStore(str(tmp_path / "data" / "checkin.json"))
    sch = _build(tmp_path, rows=[], upstream=FakeUpstream(), checkin_store=store,
                 codearts_cred_fn=lambda: {"name": "ca1"},
                 codearts_checkin_fn=lambda: ClaimResult(
                     ClaimKind.INACTIVE, 0, "当前不可领取（status=X）"))
    sch.run_manual("checkin")
    single = store.snapshot()[0]
    assert single["results"][0]["status"] == "fail" and single["fail"] == 1
    assert single["results"][0]["detail"] == "当前不可领取（status=X）"


# ---- 10. doubao row_fn 流水行 ----

def test_doubao_row_fn_maps_every_branch(tmp_path):
    rows = []
    gate = doubao_checkin.DayGate(str(tmp_path / "state"))
    seen = {"n": 0}

    def detail(cookie):
        seen["n"] += 1
        return {"has_sign": True, "checked_in": seen["n"] == 2}, ""

    runner = doubao_checkin.DoubaoCheckin(
        detail_fn=detail, checkin_fn=lambda c: ("ok", "checked_in_today=true after write"),
        gate=gate)
    out = doubao_checkin.make_extra_checkin(
        runner, [{"name": "d1", "cookie": "ck", "has_mstoken": True}],
        row_fn=rows.append)()
    assert out[0].status == "ok"
    assert rows[0]["status"] == "ok" and rows[0]["name"] == "d1"  # ok→ok

    # 当日闸已打 → skipped → 流水记 error（wb2a 每分支写账保真）
    rows2 = []
    out2 = doubao_checkin.make_extra_checkin(
        runner, [{"name": "d1", "cookie": "ck", "has_mstoken": True}],
        row_fn=rows2.append)()
    assert out2[0].status == "skipped"
    assert rows2[0]["status"] == "error"


def test_doubao_ledger_row_pure_mapper():
    row = doubao_checkin.ledger_row("d1", "confirming", "write submitted days=3 reward=", now=NOW)
    assert row["status"] == "error" and row["days"] == 3 and "reward" not in row
    assert row["ts"] == int(NOW.timestamp())
    row2 = doubao_checkin.ledger_row("d1", "confirmed", "x", now=NOW)
    assert row2["status"] == "ok"


def test_wiring_writes_doubao_usage_ledger(tmp_path):
    usage = tmp_path / "data" / "usage_checkin.jsonl"
    state = tmp_path / "state"
    seen = {"n": 0}
    def _detail(c):
        seen["n"] += 1
        return {"has_sign": True, "checked_in": seen["n"] >= 2}, ""
    sch = _build(tmp_path, rows=[],
                 doubao_accounts_fn=lambda: [{"name": "d1", "cookie": "ck", "has_mstoken": True}],
                 doubao_detail_fn=_detail,
                 doubao_checkin_fn=lambda c: ("ok", "checked_in_today=true after write"),
                 doubao_ledger_path=str(usage), doubao_state_dir=str(state))
    sch.run_manual("checkin")
    lines = [json.loads(x) for x in usage.read_text(encoding="utf-8").splitlines()]
    assert lines and lines[0]["status"] == "ok" and lines[0]["name"] == "d1"
    # DayGate 用真实钟落当日文件（文件名含运行日）：断言闸已 mark
    gate = doubao_checkin.DayGate(str(state))
    assert gate.attempted("doubao", "d1") is True


# ---- 11. DayGate 共用路径 ----

def test_daygate_default_dir_shared_with_wb2a(monkeypatch):
    monkeypatch.delenv("WB2A_COMP_STATE_DIR", raising=False)
    assert wiring.DEFAULT_DOUBAO_STATE_DIR == str(
        Path(scripts.repo_root()) / "scripts" / "wb2a_compensation" / "state")


def test_daygate_cross_instance(tmp_path):
    g1 = doubao_checkin.DayGate(str(tmp_path))
    assert g1.attempted("doubao", "d1") is False
    g1.mark("doubao", "d1", "fail")
    g2 = doubao_checkin.DayGate(str(tmp_path))  # 重启/脚本另一实例共用同一文件
    assert g2.attempted("doubao", "d1") is True
    assert g2.data["doubao"]["d1"]["outcome"] == "fail"


# ---- 12. D2 doubao_log + workbuddy.next ----

def _fake_sched_view(next_iso="2026-12-05T09:07:00+08:00", zero=False):
    class _T:
        def is_zero(self):
            return zero

        def isoformat(self):
            return next_iso

    class _S:
        def checkin_schedule(self):
            return True, [9], 7

        def next_checkin_at(self, now=None):
            return _T()

    return _S()


def test_checkin_router_doubao_log_and_next(tmp_path):
    from fastapi import FastAPI
    from starlette.testclient import TestClient
    from python_migration.unified_api.panel.checkin_api import build_checkin_router

    (tmp_path / "data").mkdir(exist_ok=True)
    log_path = tmp_path / "data" / "usage_checkin.jsonl"
    good = [{"name": "a", "status": "ok", "ts": 1}, {"name": "b", "status": "error", "ts": 2},
            {"name": "c", "status": "ok", "ts": 3}]
    with open(log_path, "w", encoding="utf-8") as f:
        f.write(json.dumps(good[0], ensure_ascii=False) + "\n")
        f.write("{bad json\n")
        f.write(json.dumps(good[1], ensure_ascii=False) + "\n")
        f.write(json.dumps(good[2], ensure_ascii=False) + "\n")
    app = FastAPI()
    app.include_router(build_checkin_router(
        base=tmp_path, schedule=_fake_sched_view(), doubao_log_path=str(log_path)))
    data = TestClient(app).get("/api/panel/checkin").json()["data"]
    # 倒序（新→旧）+ 跳坏行 + cap
    assert data["doubao_log"]["records"] == [good[2], good[1], good[0]]
    assert data["workbuddy"]["next"] == "2026-12-05T09:07:00+08:00"
    assert data["doubao"]["enabled"] is False


def test_doubao_log_records_cap(tmp_path):
    log_path = tmp_path / "usage_checkin.jsonl"
    with open(log_path, "w", encoding="utf-8") as f:
        for i in range(5):
            f.write(json.dumps({"name": f"a{i}", "status": "ok", "ts": i}) + "\n")
    rows = checkin_history.doubao_log_records(str(log_path), limit=2)
    assert [r["name"] for r in rows] == ["a4", "a3"]  # 倒序 + cap
    assert len(checkin_history.doubao_log_records(str(log_path))) == 5


def test_checkin_router_next_zero_is_none(tmp_path):
    from fastapi import FastAPI
    from starlette.testclient import TestClient
    from python_migration.unified_api.panel.checkin_api import build_checkin_router

    (tmp_path / "data").mkdir(exist_ok=True)
    app = FastAPI()
    app.include_router(build_checkin_router(
        base=tmp_path, schedule=_fake_sched_view(zero=True)))
    data = TestClient(app).get("/api/panel/checkin").json()["data"]
    assert data["workbuddy"]["next"] is None  # 零值 → omitempty 语义回 None


# ---- 13. /status task_ledger ----

def test_status_task_ledger_shape():
    store = taskledger.Store("")
    r = taskledger.Run(kind="checkin", trigger="schedule", started=NOW, finished=NOW,
                       elapsed="0s", total=1, ok=1)
    store.Record(r)
    cfg = prod_config.ProdConfig(listen="127.0.0.1:8900", api_key="k")
    body = status_view.build_go_status(cfg, task_ledger=store)
    tl = body["task_ledger"]
    assert set(tl) == {"runs", "retry"}  # 两键恒写
    assert list(tl["runs"]["checkin"].keys()) == [
        "kind", "trigger", "started", "finished", "elapsed", "total", "ok",
        "already", "fail", "skipped", "all_failed", "note"]
    body2 = status_view.build_go_status(cfg)
    assert "task_ledger" not in body2  # 未接线不写键


# ---- 14. CheckinScheduleView 契约 ----

def test_checkin_schedule_view_contract(tmp_path):
    sch = _build(config_raw={"schedule": {"checkin_hours": [9, 21], "jitter_minutes": 15}})
    view = wiring.CheckinScheduleView(sch)
    enabled, hours, jitter = view.checkin_schedule()
    assert enabled is True and hours == [9, 21] and jitter == 15
    nxt = view.next_checkin_at(datetime(2026, 12, 5, 10, 0, 0))
    assert nxt.is_zero() is False
    assert nxt.isoformat().startswith("2026-12-0")

    sch2 = _build(config_raw={"schedule": {"checkin_enabled": False}})
    view2 = wiring.CheckinScheduleView(sch2)
    assert view2.checkin_schedule()[0] is False
    assert view2.next_checkin_at(NOW).is_zero() is True  # Go 零时间语义


# ---- 15. 调度线程生命周期 ----

def test_scheduler_thread_lifecycle(tmp_path):
    sch = _build(tmp_path)
    th = wiring.start_scheduler_thread(sch)
    try:
        assert th.is_alive()
        at, kinds = sch.next_wake()
        now = sch.now()
        assert at is not None and kinds
        assert now < at < now + timedelta(hours=25)
    finally:
        wiring.stop_scheduler_thread(sch, th, timeout=30)
    assert not th.is_alive()
    assert not th.is_alive()  # join 干净、可重复 stop


# ---- 16. sched_run.py --dry-run ----

def test_sched_run_cli_dry_run(tmp_path):
    root = Path(scripts.repo_root())
    checkin_json = root / "data" / "checkin.json"
    before = checkin_json.read_bytes() if checkin_json.exists() else None
    proc = subprocess.run(
        [sys.executable, "scripts/sched_run.py", "checkin", "--dry-run"],
        cwd=str(root), capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert "checkin" in proc.stdout
    after = checkin_json.read_bytes() if checkin_json.exists() else None
    assert after == before  # dry-run 不写任何流水


# ---- 17. prod_server 调度线程挂载冒烟 ----

def test_prod_server_scheduler_mount_smoke(monkeypatch):
    """prod_server P6 挂载（真实磁盘装配，零上游 IO）：app.state.scheduler 六 kind
    全注册、/status 带 task_ledger、checkin router 收 schedule/doubao_log 穿线、
    停机 shutdown 钩子 stop() + join 干净。

    🔴 线程 patch 挡真启：真线程会按整点真实打上游（豆包红线单写/日），本测试只验
    装配穿线；线程生命周期判据由 test 15 覆盖。
    """
    from starlette.testclient import TestClient
    from python_migration.unified_api import prod_gateway as pg, prod_server, shadow_auth

    started: dict = {}

    class _StubThread:
        def join(self, timeout=None):
            started["joined"] = True

    def _fake_start(sch):
        started["sch"] = sch
        return _StubThread()

    monkeypatch.setattr(wiring, "start_scheduler_thread", _fake_start)
    captured: dict = {}
    _orig_router = pg.checkin_api.build_checkin_router

    def _spy_router(**kw):
        captured.update(kw)
        return _orig_router(**kw)

    monkeypatch.setattr(pg.checkin_api, "build_checkin_router", _spy_router)
    test_key = "sk-sched-selftest-7f3a9c"
    monkeypatch.setattr(shadow_auth, "load_api_key", lambda: test_key)

    app = prod_server.build_app_from_disk(prod=True, scheduler=True)
    sch = started.get("sch")
    assert sch is not None, "scheduler=True 且 prod=True 必须挂载调度器"
    assert app.state.scheduler is sch
    assert set(sch._handlers) == set(KINDS), "六 kind handler 全注册"
    at, kinds = sch.next_wake()
    assert at is not None and kinds, "next_wake 合理"
    # checkin router 穿线（schedule 排程视图 + 豆包流水读路径）
    assert captured.get("schedule") is not None, "checkin_schedule 必须穿线到 checkin router"
    enabled, hours, jitter_m = captured["schedule"].checkin_schedule()
    assert enabled is True and list(hours) == list(sch.spec.hours["checkin"])
    assert captured.get("doubao_log_path", "").endswith("usage_checkin.jsonl")
    with TestClient(app, headers={"Authorization": "Bearer " + test_key}) as client:
        body = client.get("/status").json()
        assert "task_ledger" in body, "D8：/status 必须带 task_ledger 键块"
        assert "runs" in body["task_ledger"]
    # with 退出 → shutdown 钩子 stop() + join 干净
    assert sch.stop_event.is_set(), "停机必须 sch.stop()"
    assert started.get("joined") is True, "停机必须 join 调度线程"


# ---- 18. 豆包 extra 三 fn 齐备门（2026-12-07 禁用豆包签到配套）----

def test_doubao_extra_gated_on_all_three_fns(tmp_path):
    """缺 doubao_checkin_fn（checkin_enabled=false 时 production_overrides 不注入）
    → 豆包 extra 整个不装：零签到写、零 usage 流水、零日详情轮询。
    三 fn 齐备才装——与 production_overrides 豆包门配对（test_prod_server 同名判据）。

    🔴 失效注入：wiring 去掉 `doubao_checkin_fn is not None` 判断 → 缺 fn 也装 extra → 红。
    """
    up = FakeUpstream()
    kw = dict(upstream=up, transport=None, repo_root=str(tmp_path),
              checkin_history_path=str(tmp_path / "data" / "checkin.json"),
              doubao_accounts_fn=lambda: [{"name": "d1", "cookie": "ck",
                                           "has_mstoken": True}],
              doubao_detail_fn=lambda c: ({"has_sign": False}, ""))
    sch = wiring.build_scheduler({}, pool=FakePool(()), auths_by_uid={}, **kw)
    assert sch.runners["checkin"]._extras == [], "缺 checkin_fn 不得装豆包 extra"
    sch2 = wiring.build_scheduler(
        {}, pool=FakePool(()), auths_by_uid={},
        **{**kw, "doubao_checkin_fn": lambda c: ("ok", "done")})
    assert len(sch2.runners["checkin"]._extras) == 1, "三 fn 齐备必须装豆包 extra"
