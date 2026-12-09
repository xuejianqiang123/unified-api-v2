"""P6 生产装配：六类排程 handler + 台账 + 签到流水回写 + 调度线程。

Go 对拍锚点：scheduler/ledger.go recordRun、scheduler.go runCheckin/runTravel/
runActivity/runKeepalive/runScriptTask、main.go codeArtsCheckin 闭包 + buildCheckinReport、
accountGap（random_schedule.go:16）、travel.go 三常量（800ms/800ms/1500ms）。

六 handler 镜像 Go 循环：checkin（BusyError→空 tally 照记）、travel/activity（handler
自写循环 + account_gap + _sleep 中断）、keepalive（run() tally 映射）、school/cat
（run_script → total=ok+fail）。record_run 镜像 Go recordRun：map_trigger、go_duration_ms、
all_failed 判定、PlanRetry + 两条 WARN 逐字文案。

零三方、不碰 relay 号池单写者文件、不盲写签到、不逆向签名。
"""
from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional

from .. import auth as auth_mod
from .. import config as config_mod
from .. import taskledger
from . import checkin as checkin_mod
from . import checkin_history
from . import codearts_checkin as codearts_mod
from . import core
from . import doubao_checkin as doubao_mod
from . import scripts
from . import travel as travel_mod
from .activity import ActivityInterrupted, ActivityRunner
from .checkin import CheckinOutcome, CheckinRunner
from .keepalive import KeepaliveRunner

__all__ = [
    "DEFAULT_DOUBAO_STATE_DIR",
    "CheckinPoolAdapter",
    "CheckinScheduleView",
    "Tally",
    "build_scheduler",
    "build_scheduler_from_disk",
    "go_duration_ms",
    "make_on_checkin_done",
    "map_trigger",
    "record_run",
    "start_scheduler_thread",
    "stop_scheduler_thread",
]

_CST = timezone(timedelta(hours=8))
_LOG = logging.getLogger(__name__)

DEFAULT_DOUBAO_STATE_DIR = str(
    Path(scripts.repo_root()) / "scripts" / "wb2a_compensation" / "state")

# travel.go:38-46 三常量
_TRAVEL_ACCOUNT_DELAY = 0.8   # travelAccountDelay = 800ms
_ACTIVITY_ACCOUNT_DELAY = 0.8  # activityAccountDelay = 800ms
_ACTIVITY_REPORT_GAP = 1.5    # activityReportGap = 1500ms

# Go Duration.String：Round(ms) 半数远离零 → 分段拼接（无补零、小数尾零裁剪）。
def go_duration_ms(delta: timedelta) -> str:
    total_us = (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    if total_us >= 0:
        ms = (total_us + 500) // 1000
    else:
        ms = -((-total_us + 500) // 1000)
    if ms == 0:
        return "0s"
    if abs(ms) < 1000:
        return f"{ms}ms"
    total_secs = abs(ms) // 1000
    frac_ms = abs(ms) % 1000
    hours = total_secs // 3600
    mins = (total_secs % 3600) // 60
    secs = total_secs % 60
    if frac_ms > 0:
        secs_str = f"{secs}.{frac_ms:03d}".rstrip("0")
    else:
        secs_str = f"{secs}"
    if hours > 0:
        return f"{hours}h{mins}m{secs_str}s"
    if mins > 0:
        return f"{mins}m{secs_str}s"
    return f"{secs_str}s"


def map_trigger(trigger: str) -> str:
    """Go triggerSchedule="schedule"：dispatch 收 "scheduled"，台账写 "schedule"。"""
    return "schedule" if trigger == "scheduled" else trigger


@dataclass
class Tally:
    total: int = 0
    ok: int = 0
    already: int = 0
    fail: int = 0
    skipped: int = 0
    note: str = ""
    interrupted: bool = False


def record_run(scheduler: Any, kind: str, trigger: str,
               started: datetime, tally: Tally, *,
               log: Callable[[str], None] | None = None) -> None:
    """Go recordRun（ledger.go:45-78）逐字镜像。"""
    do_log = log or (lambda m: _LOG.warning(m))
    finished = scheduler.now()
    elapsed = go_duration_ms(finished - started)
    all_failed = (not tally.interrupted and tally.fail > 0
                  and tally.ok + tally.already == 0)
    note = tally.note
    if tally.interrupted:
        note = checkin_mod.join_detail(note, "interrupted")
    r = taskledger.Run(
        kind=kind, trigger=map_trigger(trigger),
        started=started, finished=finished, elapsed=elapsed,
        total=tally.total, ok=tally.ok, already=tally.already,
        fail=tally.fail, skipped=tally.skipped,
        all_failed=all_failed, note=note)
    scheduler.ledger.Record(r)
    if trigger == "manual" or not all_failed:
        return
    delay = timedelta(minutes=scheduler.spec.retry_delay_minutes)
    d = scheduler.ledger.PlanRetry(kind, finished, delay,
                                   scheduler.spec.retry_max_per_day)
    if d.reason == "":
        at_str = d.at.strftime("%H:%M")
        do_log(f"WARN: {kind} 本轮全灭（fail={tally.fail} ok={tally.ok} "
               f"already={tally.already}）—— {at_str} 自动重试"
               f"（当日第 {d.used} 次，schedule.retry_delay_minutes）")
    else:
        do_log(f"WARN: {kind} 本轮全灭（fail={tally.fail}）但未安排重试："
               f"{d.reason}（schedule.retry_delay_minutes / schedule.retry_max_per_day）")


class CheckinPoolAdapter:
    """pool 无 auth_by_uid → 适配器补上；其余方法委托原 pool。"""

    def __init__(self, pool: Any, auths_by_uid: dict[str, Any]) -> None:
        self._pool = pool
        self._auths = auths_by_uid

    def auth_by_uid(self, uid: str) -> Any:
        return self._auths.get(uid)

    def list_status(self) -> list[dict]:
        return self._pool.list_status()

    def note_session_dead(self, uid: str) -> bool:
        return self._pool.note_session_dead(uid)

    def clear_session_dead(self, uid: str) -> None:
        self._pool.clear_session_dead(uid)

    def note_refresh_ok(self, uid: str) -> None:
        self._pool.note_refresh_ok(uid)

    def note_refresh_fail(self, uid: str, err: str) -> None:
        self._pool.note_refresh_fail(uid, err)

    def reenable_if_credits(self, uid: str, remain: int) -> None:
        self._pool.reenable_if_credits(uid, remain)

    def set_credits_detailed(self, uid: str, remain: int, expiring: int) -> None:
        self._pool.set_credits_detailed(uid, remain, expiring)

    def save(self, *, forced: bool = False) -> None:
        self._pool.save(forced=forced)


def make_on_checkin_done(store: Any, realm_fn: Callable[[str], str],
                         ) -> Callable[[List[CheckinOutcome], datetime, datetime], None]:
    """Go OnCheckinDone + buildCheckinReport 同构：批记录写 checkin.json。

    行键序 uid, nickname?, realm?, status, credits?, detail?（Go CheckinResult
    struct 序；realm 空 → omitempty 省略）。
    """
    def _on_done(outcomes: List[CheckinOutcome], started: datetime,
                 finished: datetime) -> None:
        results: list[dict[str, Any]] = []
        for oc in outcomes:
            row: dict[str, Any] = {"uid": oc.uid}
            if oc.nickname:
                row["nickname"] = oc.nickname
            realm = realm_fn(oc.uid) if realm_fn else ""
            if realm:
                row["realm"] = realm
            row["status"] = oc.status
            if oc.credits is not None:
                row["credits"] = oc.credits
            if oc.detail:
                row["detail"] = oc.detail
            results.append(row)
        report = {
            "total": len(outcomes),
            "ok": sum(1 for o in outcomes if o.status == "ok"),
            "already": sum(1 for o in outcomes if o.status == "already"),
            "fail": sum(1 for o in outcomes if o.status == "fail"),
            "skipped": sum(1 for o in outcomes if o.status == "skipped"),
            "results": results,
        }
        try:
            store.append(report, started, finished)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("checkin history append failed: %s", exc)
    return _on_done


# ---- CheckinScheduleView（面板契约） ----

class _ZeroTime:
    def is_zero(self) -> bool:
        return True

    def isoformat(self) -> str:
        return "0001-01-01T00:00:00Z"


class _TimeView:
    def __init__(self, dt: datetime | None) -> None:
        self._dt = dt

    def is_zero(self) -> bool:
        return self._dt is None

    def isoformat(self) -> str:
        return self._dt.isoformat() if self._dt else ""


class CheckinScheduleView:
    """checkin_history_payload / checkin_api 消费的调度器只读视图。"""

    def __init__(self, scheduler: Any) -> None:
        self._sch = scheduler

    def checkin_schedule(self) -> tuple[bool, list[int], int]:
        spec = self._sch.spec
        return (bool(spec.enabled.get("checkin", False)),
                list(spec.hours.get("checkin", ())),
                int(spec.jitter_minutes))

    def next_checkin_at(self, now: datetime | None = None):
        nxt = self._sch.next_checkin_at(now)
        return _TimeView(nxt) if nxt is not None else _ZeroTime()


# ---- handler 工厂 ----

def _accounts_from(pool: Any, auths_by_uid: dict[str, Any]) -> list[tuple]:
    out = []
    for st in pool.list_status():
        uid = st.get("uid") or ""
        a = auths_by_uid.get(uid)
        if a is not None:
            out.append((a, bool(st.get("disabled")), uid))
    return out


def _make_checkin_handler(runner: CheckinRunner, pool: Any,
                          log: Callable[[str], None] | None):
    def handler(*, kind: str, trigger: str, scheduler: Any, now: datetime) -> None:
        tally = Tally()
        try:
            outcomes = runner.run_all()
        except checkin_mod.BusyError:
            record_run(scheduler, kind, trigger, now, tally, log=log)
            return
        for oc in outcomes:
            tally.total += 1
            s = oc.status
            if s == "ok":
                tally.ok += 1
            elif s == "already":
                tally.already += 1
            elif s == "fail":
                tally.fail += 1
            elif s == "skipped":
                tally.skipped += 1
        try:
            pool.save()
        except Exception:  # noqa: BLE001
            pass
        record_run(scheduler, kind, trigger, now, tally, log=log)
    return handler


def _make_travel_handler(runner: travel_mod.TravelRunner,
                         pool: Any, auths_by_uid: dict[str, Any],
                         is_global_fn: Callable[[Any], bool],
                         log: Callable[[str], None] | None):
    def handler(*, kind: str, trigger: str, scheduler: Any, now: datetime) -> None:
        tally = Tally()
        try:
            first = True
            for a, disabled, _uid in _accounts_from(pool, auths_by_uid):
                if disabled or is_global_fn(a) or not getattr(a, "refresh_token", ""):
                    tally.skipped += 1
                    continue
                if not first:
                    gap = scheduler.account_gap(_TRAVEL_ACCOUNT_DELAY)
                    if scheduler._sleep(gap):
                        tally.interrupted = True
                        break
                first = False
                tally.total += 1
                outcome = runner.run_one(a)
                if outcome == travel_mod.TravelOutcome.OK:
                    tally.ok += 1
                elif outcome == travel_mod.TravelOutcome.FAILED:
                    tally.fail += 1
                else:
                    tally.skipped += 1
        finally:
            record_run(scheduler, kind, trigger, now, tally, log=log)
    return handler


def _make_activity_handler(runner: ActivityRunner,
                           pool: Any, auths_by_uid: dict[str, Any],
                           log: Callable[[str], None] | None):
    def handler(*, kind: str, trigger: str, scheduler: Any, now: datetime) -> None:
        tally = Tally()
        try:
            first = True
            for a, disabled, _uid in _accounts_from(pool, auths_by_uid):
                if disabled or not getattr(a, "access_token", ""):
                    tally.skipped += 1
                    continue
                if not first:
                    gap = scheduler.account_gap(_ACTIVITY_ACCOUNT_DELAY)
                    if scheduler._sleep(gap):
                        tally.interrupted = True
                        break
                first = False
                tally.total += 1
                try:
                    ok = runner.report(
                        a, gap_fn=lambda: not scheduler._sleep(_ACTIVITY_REPORT_GAP))
                except ActivityInterrupted:
                    tally.interrupted = True
                    break
                except Exception:  # noqa: BLE001
                    tally.fail += 1
                    continue
                if ok:
                    tally.ok += 1
                    runner.check_streak(a)
                    try:
                        travel_mod.TravelRunner(runner._up, runner._sched).adopt_force(a)
                    except Exception:  # noqa: BLE001
                        pass
                    runner.claim_rewards(a)
                else:
                    tally.fail += 1
        finally:
            record_run(scheduler, kind, trigger, now, tally, log=log)
    return handler


def _make_keepalive_handler(runner: KeepaliveRunner,
                            pool: Any, auths_by_uid: dict[str, Any],
                            log: Callable[[str], None] | None):
    def handler(*, kind: str, trigger: str, scheduler: Any, now: datetime) -> None:
        tally = Tally()
        accounts = _accounts_from(pool, auths_by_uid)
        result = runner.run(accounts)
        tally.total = result.get("total", 0)
        tally.ok = result.get("ok", 0)
        tally.fail = result.get("fail", 0)
        tally.skipped = result.get("skipped", 0)
        record_run(scheduler, kind, trigger, now, tally, log=log)
    return handler


def _make_script_handler(name: str, commands_fn: Callable[[], list],
                         repo_root_str: str, script_runner: Any,
                         log: Callable[[str], None] | None):
    def handler(*, kind: str, trigger: str, scheduler: Any, now: datetime) -> None:
        tally = Tally()
        ok, fail, note = scripts.run_script(
            name, repo_root_str, commands_fn(), runner=script_runner)
        tally.total = ok + fail
        tally.ok = ok
        tally.fail = fail
        tally.note = note
        record_run(scheduler, kind, trigger, now, tally, log=log)
    return handler


# ---- extras 闭包 ----

def _make_codearts_extra(codearts_cred_fn: Callable[[], dict],
                         codearts_checkin_fn: Callable[[], Any],
                         checkin_store: Any,
                         now_fn: Callable[[], datetime]):
    """Go main.go codeArtsCheckin 闭包同构：当日守卫 → 三连 → 单记录 → 批记录 outcome。

    Go quirk 保真：单记录 status 映射仅 claimed→ok / already-claimed→already /
    其余（含 inactive）→fail；批记录走 claim_to_outcome（inactive→skipped）。
    """
    def _extra() -> list:
        cred = codearts_cred_fn()
        name = cred.get("name") or "unknown"
        now = now_fn()
        if codearts_mod.code_arts_signed_today(checkin_store, now):
            return [CheckinOutcome(uid="codearts:" + name, nickname=name,
                                   status="skipped", detail="already signed today")]
        res = codearts_checkin_fn()
        _SINGLE = {"claimed": "ok", "already-claimed": "already"}
        single_status = _SINGLE.get(res.kind, "fail")
        row: dict[str, Any] = {"uid": "codearts:" + name, "nickname": name,
                               "status": single_status}
        if res.credit > 0:
            row["credits"] = res.credit
        if res.message:
            row["detail"] = res.message
        row["provider"] = "codearts"
        single_report = {
            "total": 1,
            "ok": 1 if single_status == "ok" else 0,
            "already": 1 if single_status == "already" else 0,
            "fail": 1 if single_status == "fail" else 0,
            "skipped": 1 if single_status == "skipped" else 0,
            "results": [row],
        }
        checkin_store.append(single_report, now, now)
        return [codearts_mod.claim_to_outcome(name, res)]
    return _extra


def _make_doubao_extra(doubao_accounts_fn: Callable[[], list],
                       doubao_detail_fn: Callable | None,
                       doubao_checkin_fn: Callable | None,
                       doubao_state_dir: str,
                       doubao_ledger_path: str | None,
                       log: Callable[[str], None] | None):
    """豆包 extras（红线守卫链）：每号一行 usage 流水（D5 row_fn 保真）。"""
    def _extra() -> list:
        accounts = doubao_accounts_fn()
        if not accounts:
            return []
        gate = doubao_mod.DayGate(doubao_state_dir)
        row_fn = None
        if doubao_ledger_path:
            def row_fn(row: dict) -> None:  # noqa: F811
                checkin_history.append_checkin_log(doubao_ledger_path, row)
        runner = doubao_mod.DoubaoCheckin(
            detail_fn=doubao_detail_fn, checkin_fn=doubao_checkin_fn,
            gate=gate, log=log)
        return doubao_mod.make_extra_checkin(runner, accounts, row_fn=row_fn)()
    return _extra


# ---- 装配 ----

def build_scheduler(config_raw: dict | None, *,
                    pool: Any, auths_by_uid: dict[str, Any],
                    transport: Any = None,
                    upstream: Any = None,
                    refresh_fn: Callable[[Any], None] | None = None,
                    checkin_store: Any = None,
                    extra_checkins: list | None = None,
                    ledger: Any = None,
                    clock: Callable[[], datetime] | None = None,
                    sleep: Callable[[float], bool] | None = None,
                    log: Callable[[str], None] | None = None,
                    repo_root: str | None = None,
                    global_enabled: bool = True,
                    script_runner: Any = None,
                    checkin_history_path: str | None = None,
                    doubao_ledger_path: str | None = None,
                    doubao_state_dir: str | None = None,
                    doubao_detail_fn: Callable | None = None,
                    doubao_checkin_fn: Callable | None = None,
                    doubao_accounts_fn: Callable[[], list] | None = None,
                    codearts_cred_fn: Callable[[], dict] | None = None,
                    codearts_checkin_fn: Callable[[], Any] | None = None,
                    expiring_soon_seconds: int = 0,
                    ) -> core.Scheduler:
    """装配六类排程调度器（构造零副作用：不启线程、不打上游）。"""
    do_log = log or (lambda m: _LOG.warning(m))
    # spec：schedule_from_json overlay → resolve（normalize 大声失败）
    schedule = config_mod.schedule_from_json((config_raw or {}).get("schedule"))
    spec = core.resolve(schedule)
    # ledger
    if ledger is None:
        ledger_path = spec.ledger_file or ""
        ledger = taskledger.Store(ledger_path)
    # checkin_store：注入的不 load，自构造的 load
    if checkin_store is None:
        ch_path = checkin_history_path or str(
            Path(repo_root or scripts.repo_root()) / "data" / "checkin.json")
        checkin_store = checkin_history.CheckinHistoryStore(ch_path)
        checkin_store.load()
    # pool adapter（补 auth_by_uid）
    adapter = CheckinPoolAdapter(pool, auths_by_uid)
    # is_global_fn：Go a.IsGlobal() 经 auth.Realm() 统一判定
    def is_global_fn(a: Any) -> bool:
        return auth_mod.is_global(a, global_enabled)
    # refresh_fn 默认包装：refresh 成功后 backfill_realm（修 _try_refresh 缝失效）
    if refresh_fn is None:
        def refresh_fn(a: Any) -> None:  # noqa: F811
            _default_refresh(a, transport, global_enabled)
    # repo_root
    root_str = repo_root or scripts.repo_root()
    # 创建 scheduler（先建后补 handler，破循环依赖）
    sch = core.Scheduler(spec, ledger=ledger, handlers={},
                         clock=clock, sleep=sleep)
    # runners
    # 批记录 started/finished 与 extras 单记录同用 sch.now（_CST 带时区）：
    # naive datetime 会被 format_rfc3339 按 UTC 贴 Z，面板按本地渲染即 +8h 错位
    # （2026-12-06「17:00 未来时间」根因——同一 run 批记录 Z、单记录 +08:00 两套口径）。
    checkin_runner = CheckinRunner(
        pool=adapter, upstream=upstream, refresh=refresh_fn,
        extras=[], on_checkin_done=None, log=do_log,
        clock=clock or sch.now, is_global_fn=is_global_fn,
        expiring_soon_seconds=expiring_soon_seconds)
    travel_runner = travel_mod.TravelRunner(upstream, sch)
    activity_runner = ActivityRunner(upstream, sch,
                                     report_count=spec.activity_report_count)
    keepalive_runner = KeepaliveRunner(adapter, refresh_fn)
    # extras（懒加载：闭包内调 fns，构造零 IO）
    extras: list = list(extra_checkins or [])
    if codearts_cred_fn is not None and codearts_checkin_fn is not None:
        extras.append(_make_codearts_extra(
            codearts_cred_fn, codearts_checkin_fn, checkin_store, sch.now))
    if (doubao_accounts_fn is not None and doubao_detail_fn is not None
            and doubao_checkin_fn is not None):
        extras.append(_make_doubao_extra(
            doubao_accounts_fn, doubao_detail_fn, doubao_checkin_fn,
            doubao_state_dir or DEFAULT_DOUBAO_STATE_DIR,
            doubao_ledger_path, do_log))
    checkin_runner._extras = extras
    # on_checkin_done（realm 现查 auths_by_uid）
    def _realm_fn(uid: str) -> str:
        a = auths_by_uid.get(uid)
        return getattr(a, "realm", "") if a else ""
    checkin_runner._on_done = make_on_checkin_done(checkin_store, _realm_fn)
    # handlers
    sch._handlers.update({
        "checkin": _make_checkin_handler(checkin_runner, adapter, do_log),
        "travel": _make_travel_handler(travel_runner, adapter, auths_by_uid,
                                       is_global_fn, do_log),
        "activity": _make_activity_handler(activity_runner, adapter,
                                           auths_by_uid, do_log),
        "keepalive": _make_keepalive_handler(keepalive_runner, adapter,
                                             auths_by_uid, do_log),
        "school": _make_script_handler("school", scripts.school_commands,
                                       root_str, script_runner, do_log),
        "cat": _make_script_handler("cat", scripts.cat_commands,
                                    root_str, script_runner, do_log),
    })
    sch.runners = {
        "checkin": checkin_runner, "travel": travel_runner,
        "activity": activity_runner, "keepalive": keepalive_runner,
    }
    return sch


def _default_refresh(a: Any, transport: Any, global_enabled: bool) -> None:
    """默认 refresh_fn：upstream_refresh.refresh_token + backfill_realm（修缝失效）。"""
    from .. import upstream_headers, upstream_refresh
    if transport is None:
        raise RuntimeError("no transport for refresh")
    chat_base = ("https://www.workbuddy.ai"
                 if auth_mod.is_global(a, global_enabled)
                 else "https://copilot.tencent.com")
    def _headers(temp: Any) -> dict:
        return upstream_headers.refresh_headers(
            temp, client_version="", cli_version="",
            global_enabled=global_enabled)
    upstream_refresh.refresh_token(a, transport, now_fn=datetime.now,
                                   chat_base=chat_base, header_fn=_headers)
    auth_mod.backfill_realm(a)  # CheckinRunner._try_refresh 缝失效修复


def build_scheduler_from_disk(*, repo_root: str | None = None,
                              **overrides: Any) -> core.Scheduler:
    """从磁盘装配（CLI / prod_server 共享）：config.json + auths/ + data/state.json。"""
    root = Path(repo_root) if repo_root else Path(scripts.repo_root())
    config_raw = json.loads((root / "config.json").read_text(encoding="utf-8"))
    from .. import pool as pool_mod
    from ..osfs import OsFS
    # fs=OsFS 与 prod_server._build_app 同形（Pool 缺省 FakeFS 内存盘会静默空载）。
    pool = pool_mod.Pool("data/state.json", fs=OsFS(base=str(root)))
    pool.load()
    auth_dir = root / "auths"
    # load_dir（Go LoadDir 同构，prod_server 同款）：曾手搓 glob+load_auth（API 不存在）
    # 被裸 except 吞成空表 → 池签到全员 no credentials 空转。
    auths_by_uid = {a.uid: a for a in auth_mod.load_dir(str(auth_dir)) if a.uid}
    return build_scheduler(config_raw, pool=pool, auths_by_uid=auths_by_uid,
                           repo_root=str(root), **overrides)


# ---- 线程生命周期 ----

def start_scheduler_thread(sch: core.Scheduler) -> threading.Thread:
    th = threading.Thread(target=sch.run, daemon=True, name="unified-scheduler")
    th.start()
    return th


def stop_scheduler_thread(sch: core.Scheduler, th: threading.Thread,
                          timeout: float = 30) -> None:
    sch.stop()
    th.join(timeout=timeout)
