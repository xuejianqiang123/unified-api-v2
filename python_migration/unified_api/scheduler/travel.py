"""P4 travel 状态机（Go scheduler/travel.go:89-248 逐字镜像）。

单账号单趟巡检：BuddyInfo → 无猫领养 / 有猫按 status 分派出/领奖/跳过。
travelOutcome 三分（ok/skipped/failed）：skip 是预期正常态，不计入 AllFailed 的 fail
（Go travel.go:25-36 注释——算成失败会误触发当日重试）。
D4 门控：global 账号跳过（无猫猫旅行体系），不发起任何上游调用。
零三方、零 IO（全部经注入 upstream）、当日幂等复用 P1 Scheduler.claim_day。
"""
from __future__ import annotations

from enum import IntEnum
from typing import Any

__all__ = ["TravelOutcome", "TravelRunner"]

_LOCATION_ID = 4  # travel.go:17 固定地点 4（4 地点收益/时长相同，无最优解）
_STATE_IDLE = "idle"
_STATE_TRAVELING = "traveling"
_STATE_ARRIVED = "arrived"


class TravelOutcome(IntEnum):
    """Go travel.go:30-36：ok / skipped / failed。"""

    OK = 0
    SKIPPED = 1
    FAILED = 2


class TravelRunner:
    """注入 upstream（P2 UpstreamTasks）+ scheduler（P1 core 的 claim_day/now）。"""

    def __init__(self, upstream: Any, scheduler: Any) -> None:
        self._up = upstream
        self._sched = scheduler

    def _is_global(self, a: Any) -> bool:
        realm = getattr(a, "realm", "")
        return isinstance(realm, str) and realm.lower() == "global"

    def run_one(self, a: Any) -> TravelOutcome:
        """Go travelOne（travel.go:130-156）：最多一个动作，不轮询不等待。"""
        try:
            buddy = self._up.buddy_info(a)
        except Exception:
            return TravelOutcome.FAILED
        if buddy is None:
            return self.adopt(a, force=False)
        try:
            state = self._up.travel_status(a)
        except Exception:
            return TravelOutcome.FAILED
        st = state.get("state", "")
        if st == _STATE_ARRIVED:
            return self._claim(a, state)
        if st == _STATE_IDLE:
            return self._depart(a, state)
        return TravelOutcome.SKIPPED  # traveling / unknown 都跳过

    def _depart(self, a: Any, state: dict[str, Any]) -> TravelOutcome:
        """Go travelDepart（travel.go:159-170）：daily_limit_reached → skip。"""
        if state.get("daily_limit_reached"):
            return TravelOutcome.SKIPPED
        try:
            self._up.travel_depart(a, _LOCATION_ID)
        except Exception:
            return TravelOutcome.FAILED
        return TravelOutcome.OK

    def _claim(self, a: Any, state: dict[str, Any]) -> TravelOutcome:
        """Go travelClaim（travel.go:173-185）：arrived 但无 record_id → skip。"""
        rid = state.get("record_id", 0)
        if not rid:
            return TravelOutcome.SKIPPED
        try:
            self._up.travel_claim(a, int(rid))
        except Exception:
            return TravelOutcome.FAILED
        return TravelOutcome.OK

    def adopt(self, a: Any, *, force: bool = False) -> TravelOutcome:
        """Go adoptBuddy（travel.go:213-234）：同意协议（幂等）→ buddy/first。

        force=True 豁免 adoptTried 当日防抖（Go travelAdoptForce，活跃上报补满对话量后重试）。
        conversation 门槛未达（400 first_buddy）→ 记当日已试 + skip（不重试轰炸）。
        """
        uid = getattr(a, "uid", "")
        if not force and self._sched.claimed_today("adopt", uid):
            return TravelOutcome.SKIPPED
        try:
            self._up.buddy_agreement(a)
        except Exception:
            return TravelOutcome.FAILED
        try:
            self._up.buddy_first(a)
        except Exception as exc:
            if self._up.is_buddy_task_incomplete(exc):
                self._sched.claim_day("adopt", uid)
                return TravelOutcome.SKIPPED
            return TravelOutcome.FAILED
        return TravelOutcome.OK

    def adopt_force(self, a: Any) -> TravelOutcome:
        """Go travelAdoptForce（travel.go:198-208）：有猫跳过，无猫 force 领养。"""
        try:
            buddy = self._up.buddy_info(a)
        except Exception:
            return TravelOutcome.FAILED  # 只读失败静默（Go 只记日志）
        if buddy is not None:
            return TravelOutcome.SKIPPED
        return self.adopt(a, force=True)

    def run_all(self, accounts: list[tuple[Any, bool]], *, trigger: str = "manual") -> dict[str, int]:
        """Go runTravel（travel.go:89-126）：遍历账号，D4 门控 + 计数聚合。

        accounts: [(auth, disabled)]；返回 {total, ok, skipped, fail}。
        账号间限速由调用方在循环间做（复用 P1 account_gap），本方法不 sleep。
        """
        tally = {"total": 0, "ok": 0, "skipped": 0, "fail": 0}
        for a, disabled in accounts:
            if disabled or self._is_global(a) or not getattr(a, "refresh_token", ""):
                tally["skipped"] += 1
                continue
            tally["total"] += 1
            outcome = self.run_one(a)
            if outcome == TravelOutcome.OK:
                tally["ok"] += 1
            elif outcome == TravelOutcome.FAILED:
                tally["fail"] += 1
            else:
                tally["skipped"] += 1
        return tally
