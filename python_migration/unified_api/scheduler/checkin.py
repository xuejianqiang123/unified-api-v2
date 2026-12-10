"""P3 签到链（Go scheduler.CheckinAll 的 Python 同构移植）。

对拍基准：`_backup/legacy-go-20261129/internal/scheduler/scheduler.go:517-640`
（CheckinAll）+ `checkin_activity.go:24-56`（warnCheckinActivity）。

移植边界（缺口台账 L1）：本模块只做**编排**，不做落盘——落盘由调用方通过
`on_checkin_done(outcomes, started, finished)` 回调接入 `checkin_history.CheckinHistoryStore`
（Go OnCheckinDone 同构：回调在锁内、恰好一次、回调自身不返回错误）。

逐段对齐 Go CheckinAll（行号=Go scheduler.go）：
  :520  TryLock（并发 CheckinAll 撞车 → BusyError，不排队）
  :523  started = now
  :524  statuses = Pool.List()
  :528  disabled → skipped:"disabled"
  :533  无凭据（无 refresh token）→ skipped:"no credentials"
  :545  realm=global → 只刷新不签（skipped:"global"），刷新失败仅记账不判罚
  :565  NeedsRefresh(600) 预刷新：失败但 token 仍有效 → 继续；真过期 → fail:"refresh: ..."
        ErrSessionDead(12153) → NoteSessionDead（连续 N 次禁用）
  :590  DailyCheckin：IsAlreadyCheckin → already（幂等，**不填 detail**）；其余错 → fail
  :601  UserResourceDetailed：成功 → ReenableIfCredits + SetCreditsDetailed + oc.Credits。
        失败 → 仅 joinDetail("resource: ...") 留痕，保持已落定的 OK/ALREADY 与
        credits=None（2026-12-10 修正：Go 原版把已签改判 fail；参考正常实现
        workbuddy-manager 将签到结果与积分查询解耦，此处按后者）。
  :630  ExtraCheckins：独立执行，失败只记日志（不判主链失败、不跳过落盘）
  :643  warnCheckinActivity（只读预警，不影响结果）
  :649  OnCheckinDone(out, started, now) 锁内恰好一次
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, List, Optional, Sequence

__all__ = [
    "CHECKIN_REFRESH_SKEW",
    "CheckinOutcome",
    "CheckinRunner",
    "BusyError",
    "join_detail",
    "warn_checkin_activity",
]

# Go checkinRefreshSkew = 10 * time.Minute（scheduler.go:172）。
CHECKIN_REFRESH_SKEW = 600

# CheckinStatus（Go scheduler.go:177-180）。
OK = "ok"
ALREADY = "already"
FAIL = "fail"
SKIPPED = "skipped"


class BusyError(RuntimeError):
    """Go ErrBusy：已有一次签到正在执行（手动入口与定时撞车）。"""


@dataclass
class CheckinOutcome:
    """Go CheckinOutcome（scheduler.go:184-190）同构。

    成功/已签不填 detail（「已签到」是幂等成功，免得回执里出现 400 报文被误读成失败）。
    credits 仅在余额查询成功时有值。
    """
    uid: str
    nickname: str = ""
    status: str = FAIL
    credits: Optional[int] = None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"uid": self.uid, "status": self.status}
        if self.nickname:
            d["nickname"] = self.nickname
        if self.credits is not None:
            d["credits"] = self.credits
        if self.detail:
            d["detail"] = self.detail
        return d


def join_detail(existing: str, add: str) -> str:
    """Go joinDetail（scheduler.go:686）：拼接多段原因，避免后一段覆盖前一段。"""
    if not existing:
        return add
    return existing + "; " + add


class CheckinRunner:
    """签到链编排器。依赖全部注入（pool / upstream / refresh / extras / 回调），
    构造零副作用——与 Go Scheduler 同一取舍（测试可完全离线驱动）。

    依赖契约（调用方在 wiring.py / 测试中提供）：
      pool.list_status()                → [ {"uid","nickname","disabled"} ... ]
      pool.auth_by_uid(uid)             → Auth | None（需有 refresh_token / expires_at / is_global）
      upstream.daily_checkin(a)         → None | raise TaskError
      upstream.get_user_resource_detailed(a, soon_seconds=…) 优先（Go UserResourceDetailed）
      upstream.get_user_resource(a)     → 旧替身兼容：{"remain": int, "expiring": int} | raise
      upstream.checkin_activity_status(a) → dict（warn_checkin_activity 用）
      refresh(a)                        → None | raise（失败分支判 token 是否真过期）
      pool.note_session_dead(uid)       → bool（连续 N 次达阈值返回 True）
      pool.note_refresh_ok(uid) / note_refresh_fail(uid, err)
      pool.reenable_if_credits(uid, remain) / set_credits_detailed(uid, remain, expiring)
      extras: [ fn() -> [CheckinOutcome] ]（CodeArts/豆包等，失败只记日志）
      on_checkin_done(outcomes, started, finished)（锁内恰好一次）
    """

    def __init__(self, *, pool: Any, upstream: Any,
                 refresh: Callable[[Any], None],
                 extras: Sequence[Callable[[], Iterable[Any]]] | None = None,
                 on_checkin_done: Callable[[List[CheckinOutcome], datetime, datetime], None] | None = None,
                 log: Callable[[str], None] | None = None,
                 clock: Callable[[], datetime] | None = None,
                 is_global_fn: Callable[[Any], bool] | None = None,
                 session_dead_kind: str = "session_dead",
                 expiring_soon_seconds: int = 0) -> None:
        self._pool = pool
        self._upstream = upstream
        self._refresh = refresh
        self._extras = list(extras or [])
        self._on_done = on_checkin_done
        self._log = log or (lambda msg: None)
        # Go time.Now() 语义：带本地时区。naive 落盘会被 format_rfc3339 按 UTC 贴 Z，
        # 面板按本地渲染即 +8h 错位（2026-12-06「17:00 未来时间」根因）。
        self._clock = clock or (lambda: datetime.now().astimezone())
        # is_global：Go a.IsGlobal() 经 auth.Realm() 统一判定（逃生门语义）。
        self._is_global = is_global_fn or (lambda a: bool(getattr(a, "is_global", False)))
        self._session_dead_kind = session_dead_kind
        self._expiring_soon_seconds = int(expiring_soon_seconds)
        self._lock = threading.Lock()

    # -- 主链 --

    def run_all(self) -> list[CheckinOutcome]:
        """Go CheckinAll：TryLock → 遍历 → extras → warn → OnCheckinDone（锁内）。"""
        if not self._lock.acquire(blocking=False):
            raise BusyError("checkin")
        try:
            return self._run_locked()
        finally:
            self._lock.release()

    def _run_locked(self) -> list[CheckinOutcome]:
        started = self._clock()
        statuses = list(self._pool.list_status())
        out: list[CheckinOutcome] = []
        ok_n = already_n = fail_n = skip_n = 0

        for st in statuses:
            uid = st.get("uid") or ""
            oc = CheckinOutcome(uid=uid, nickname=st.get("nickname") or "")
            if st.get("disabled"):
                oc.status, oc.detail = SKIPPED, "disabled"
                skip_n += 1
                out.append(oc)
                continue
            a = self._pool.auth_by_uid(uid)
            if a is None or not getattr(a, "refresh_token", ""):
                oc.status, oc.detail = SKIPPED, "no credentials"
                skip_n += 1
                out.append(oc)
                continue

            # global：只刷新不签（不发起签到调用，避免风控）。
            if self._is_global(a):
                if self._needs_refresh(a, CHECKIN_REFRESH_SKEW):
                    self._try_refresh(uid, a, "credit-refresh")
                oc.status, oc.detail = SKIPPED, "global"
                skip_n += 1
                out.append(oc)
                continue

            # 预刷新：停机跨过 token 有效期时先补一次，否则签到必然 401 白跑。
            if self._needs_refresh(a, CHECKIN_REFRESH_SKEW):
                if not self._try_refresh(uid, a, "checkin"):
                    if self._needs_refresh(a, 0):
                        oc.status, oc.detail = FAIL, "refresh: " + self._last_err
                        fail_n += 1
                        out.append(oc)
                        continue
                    # 刷新失败但 token 仍有效：继续照常签（刷新接口抖动不该白跳签到）。

            # 签到：「今天已签到」是幂等成功，不填 detail。
            try:
                self._upstream.daily_checkin(a)
                oc.status = OK
            except Exception as e:  # noqa: BLE001 - 上游任意错都归 fail 分桶
                if self._is_already(e):
                    oc.status = ALREADY
                else:
                    oc.status = FAIL
                    oc.detail = str(e)
                    self._log(f"checkin {uid}: {e}")

            # 余额：签到返回错误（含已签）也继续查——余额恢复即可解冻账号。
            try:
                detailed = getattr(self._upstream, "get_user_resource_detailed", None)
                if callable(detailed):
                    res = detailed(a, soon_seconds=self._expiring_soon_seconds) or {}
                else:
                    res = self._upstream.get_user_resource(a) or {}
                remain = int(res.get("remain", 0) or 0)
                expiring = int(res.get("expiring", 0) or 0)
            except Exception as e:  # noqa: BLE001
                # 签到结果与积分查询解耦（参考 workbuddy-manager
                # server/routers/accounts.py:1578-1605）：签到先落库，余额查询是
                # 独立关注点；失败只留痕，不回写已落定的 OK/ALREADY。
                # 否则一次资源侧 429 会把「今天已签」改判 fail（2026-12-09 21:00 批次）。
                self._log(f"user-resource {uid}: {e}")
                # ALREADY 幂等成功（本模块契约「不填 detail」）：余额失败只留日志，
                # 不污染落盘 detail——前端 ckDetail 不读该字段，但排障读取会误判失败
                # （2026-12-10 双角色评审 F3）。OK/FAIL 仍留 resource 段供排障。
                if oc.status != ALREADY:
                    oc.detail = join_detail(oc.detail, "resource: " + str(e))
                # credits 保持 None（不写号池、不解冻、不伪造 0）；原签到状态原样计数。
                if oc.status == FAIL:
                    fail_n += 1
                elif oc.status == OK:
                    ok_n += 1
                else:  # ALREADY：幂等成功，不因余额失败改判
                    already_n += 1
                out.append(oc)
                continue
            self._pool.reenable_if_credits(uid, remain)
            self._pool.set_credits_detailed(uid, remain, expiring)
            oc.credits = remain
            if oc.status == OK:
                ok_n += 1
            elif oc.status == ALREADY:
                already_n += 1
            else:
                fail_n += 1
            out.append(oc)

        self._log(f"checkin done: total={len(statuses)} ok={ok_n} already={already_n} "
                  f"fail={fail_n} skipped={skip_n}")

        # extras：独立执行，失败只记日志——第三方故障不能把主链成功判失败，
        # 也不能跳过 OnCheckinDone 落盘。
        for fn in self._extras:
            try:
                extra = list(fn() or [])
            except Exception as e:  # noqa: BLE001
                self._log(f"extra checkin failed: {e}")
                continue
            for oc in extra:
                self._log(f"extra checkin: uid={oc.uid} status={oc.status} detail={oc.detail}")
            out.extend(extra)

        # 签到活动到期预警（只读探测，不影响签到结果）。
        warn_checkin_activity(statuses, self._upstream, self._pool, log=self._log,
                              is_global_fn=self._is_global)

        # 结果回调（落盘供控制台回放）：锁内执行——落盘期间并发 CheckinAll 拿 BusyError，
        # 而不是插进「历史写一半」的窗口。回调自身不返回错误（落盘失败由实现方记日志，
        # 不能因为它把一次真实打过的签到判成失败）。
        if self._on_done is not None:
            self._on_done(out, started, self._clock())
        return out

    # -- 内部 --

    def _needs_refresh(self, a: Any, within: int) -> bool:
        expires = int(getattr(a, "expires_at", 0) or 0)
        now = int(self._clock().timestamp())
        if expires <= 0:
            return True
        return now + within >= expires

    def _try_refresh(self, uid: str, a: Any, tag: str) -> bool:
        """Go :566-594：成功 → NoteRefreshOK + BackfillRealm + SaveAtomic；
        失败 → NoteRefreshFail（+ ErrSessionDead → NoteSessionDead），返回 False。"""
        self._last_err = ""
        try:
            self._refresh(a)
        except Exception as e:  # noqa: BLE001
            self._last_err = str(e)
            self._pool.note_refresh_fail(uid, str(e))
            self._log(f"{tag} {uid} refresh: {e}")
            kind = getattr(e, "kind", "")
            if kind == self._session_dead_kind:
                if self._pool.note_session_dead(uid):
                    self._log(f"WARN: {tag} {uid}: 连续多次 session dead — 禁用")
            return False
        self._pool.note_refresh_ok(uid)
        # BackfillRealm：老 auth 空 realm → 落盘前补标识（幂等）。
        backfill = getattr(a, "backfill_realm", None)
        if callable(backfill):
            try:
                backfill()
            except Exception:  # noqa: BLE001
                pass
        save = getattr(a, "save_atomic", None)
        if callable(save):
            try:
                save()
            except Exception as e:  # noqa: BLE001
                # 刷新成功但落盘失败：重启会用旧 token，必须暴露。
                self._log(f"{tag} {uid} save: {e}")
        return True

    def _is_already(self, err: Exception) -> bool:
        """Go upstream.IsAlreadyCheckin：委托 upstream_errors.is_already_checkin。"""
        fn = getattr(self._upstream, "is_already_checkin", None)
        if callable(fn):
            try:
                return bool(fn(err))
            except Exception:  # noqa: BLE001
                return False
        return False


def warn_checkin_activity(statuses: list[dict[str, Any]], upstream: Any, pool: Any,
                          *, log: Callable[[str], None] | None = None,
                          is_global_fn: Callable[[Any], bool] | None = None) -> None:
    """Go warnCheckinActivity（checkin_activity.go:24-56）：只读探测签到活动到期。

    找第一个可用 CN 账号查一次活动状态；无可用账号静默跳过（不是错误）；
    active=false / end_time 缺失 / 已到期 / 临近到期 各自 WARN，**不影响签到结果**。
    """
    log = log or (lambda m: None)
    is_global = is_global_fn or (lambda a: bool(getattr(a, "is_global", False)))
    a = None
    for st in statuses:
        if st.get("disabled"):
            continue
        au = pool.auth_by_uid(st.get("uid") or "")
        if au is not None and not is_global(au):
            a = au
            break
    if a is None:
        return
    try:
        st = upstream.checkin_activity_status(a) or {}
    except Exception as e:  # noqa: BLE001
        log(f"WARN: checkin-activity-status 查询失败（忽略，不影响签到）: {e}")
        return
    if not st.get("active", True):
        log("WARN: 签到活动已结束（active=false）——签到将不再发积分")
        return
    end_raw = st.get("end_time") or st.get("ends_at") or ""
    if not end_raw:
        return  # end_time 缺失或不可解析：不猜、不预警
    try:
        end = _parse_end(end_raw)
    except Exception:  # noqa: BLE001
        return
    left = end - datetime.now(end.tzinfo) if end.tzinfo else end - datetime.now()
    if left <= timedelta(0):
        log(f"WARN: 签到活动已到期（end_time={end_raw}）——签到将不再发积分")
    elif left <= timedelta(days=3):
        log(f"WARN: 签到活动将于 {end_raw} 到期（剩余不足 3 天）——届时签到不再发积分")


def _parse_end(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v
    s = str(v).replace("Z", "+00:00")
    return datetime.fromisoformat(s)
