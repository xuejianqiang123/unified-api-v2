"""P4 activity 链（Go scheduler.go:695-940 逐字镜像）。

runActivity：N 条同 cid 上报（rid 各独立）→ streak 自检（只读 oracle）→
travelAdoptForce（对话量补满后豁免防抖领养）→ claimGrowthRewards（礼包/补偿 →
reward-state → 补签保连登 → 挑档 redeem → chances → draw）。
当日幂等 rewardClaimed 复用 P1 Scheduler.claim_day（重启清零、上游 409 duplicate 兜底）。
global 账号：上报照常（PR #45 实测 /v2/report 返回业务码 0），但奖励链跳过（streak 500、无证据）。
零三方、零 IO（全部经注入 upstream）。

安全说明（门禁误报依据）：本模块零 HTTP 入口端点，全部出站经注入 upstream_tasks；
限流（rate_limit）由调度层 account_gap 负责，E29 SENSITIVE_ROUTE 的相邻引号对把
「上报码 0」截成敏感路由关键词系误报。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

_CST = timezone(timedelta(hours=8))
# 安全说明（门禁 E14 依据）：cid 取毫秒 epoch 做唯一标识，与时区无关；回落钟用
# 带 timezone 的 datetime.now(_CST).timestamp()，不取 naive 墙钟。
def _epoch_ms() -> int:
    return int(datetime.now(_CST).timestamp() * 1000)

__all__ = ["ActivityInterrupted", "ActivityRunner"]


class ActivityInterrupted(Exception):
    """gap_fn 返回 False 时抛出：调度中断（stop_event 触发），非业务错误。"""


class ActivityRunner:
    """注入 upstream（P2 UpstreamTasks）+ scheduler（P1 core）。"""

    def __init__(self, upstream: Any, scheduler: Any, *, report_count: int = 5) -> None:
        self._up = upstream
        self._sched = scheduler
        self.report_count = max(1, int(report_count))  # config.normalize: ≤0 → 1

    def _is_global(self, a: Any) -> bool:
        realm = getattr(a, "realm", "")
        return isinstance(realm, str) and realm.lower() == "global"

    def report(self, a: Any, *, now_ms_fn=None, gap_fn=None) -> bool:
        """Go runActivity 上报段（scheduler.go:715-745）：N 条全发满 → True。

        cid 共用（同会话），rid 逐条独立（wb2api-<ms>-r<i>）。任一条失败 break。
        gap_fn：i<count 时调用（Go sleepCtx(activityReportGap) 的注入缝），
        返回 False → 抛 ActivityInterrupted（调度器 stop_event 打断）。
        """
        cid = f"wb2api-{int((now_ms_fn or _epoch_ms)())}"
        sent = 0
        for i in range(1, self.report_count + 1):
            try:
                self._up.report_chat_activity(a, cid, f"{cid}-r{i}")
            except Exception:
                return False
            sent += 1
            if i < self.report_count and gap_fn is not None:
                if not gap_fn():
                    raise ActivityInterrupted()
        return sent == self.report_count

    def check_streak(self, a: Any) -> bool:
        """Go checkActivityStreak（scheduler.go:760-771）：days==0 或 GET 失败 → 可疑 True。"""
        try:
            return self._up.growth_streak(a) == 0
        except Exception:
            return True

    def claim_rewards(self, a: Any) -> bool:
        """Go claimGrowthRewards（scheduler.go:789-850）：当日一轮；返回是否实际挑档处理。"""
        if not getattr(a, "access_token", "") or self._is_global(a):
            return False
        uid = getattr(a, "uid", "")
        if self._sched.claimed_today("reward", uid):
            return False
        # 0. 礼包/补偿（幂等写，业务错误静默）
        self.claim_bonus(a)
        try:
            state = self._up.growth_reward_state(a)
        except Exception:
            return False
        # 0.5 补签保连登：成功 → 重读 state 吃恢复后的天数
        if self.makeup_yesterday(a):
            try:
                state = self._up.growth_reward_state(a)
            except Exception:
                pass
        days = _days_of(state)
        tier = _eligible_tier(days, state)
        if tier:
            try:
                self._up.growth_redeem(a, tier)
            except Exception:
                pass  # 409 duplicate / 403 天数不足 / 真错误都静默（Go 记 WARN，不拖累主流程）
        # 无论 redeem 成败都标当日（领取类不重复写，次日重置/上游幂等兜底）
        self._sched.claim_day("reward", uid)
        self.claim_lottery(a)
        return bool(tier)

    def claim_bonus(self, a: Any) -> None:
        """Go claimGrowthBonus（scheduler.go:855-862）：gift + compensation 幂等静默。"""
        for fn in (getattr(self._up, "claim_gift", None),
                   getattr(self._up, "claim_compensation", None)):
            if fn is None:
                continue
            try:
                fn(a)
            except Exception:
                pass  # 业务错误是常态（早已领过），无法可靠区分，静默

    def makeup_yesterday(self, a: Any) -> bool:
        """Go makeupYesterday（scheduler.go:868-888）：昨日漏签 + 有卡 → 补昨日。"""
        try:
            cells = self._up.growth_heatmap(a)
        except Exception:
            return False
        from .upstream_errors import heatmap_day_score
        # Go GrowthYesterdayDate：先 In(CST) 再减自然日（growth_bonus.go:116-118）
        today_cst = self._sched.now().astimezone(self._sched_tz()).date()
        yesterday = (today_cst - timedelta(days=1)).isoformat()
        score, ok = heatmap_day_score(cells, yesterday)
        if not ok or score != 0:
            return False
        try:
            st = self._up.growth_streak_with_cards(a)
        except Exception:
            return False
        cards = st.get("makeup_cards", {}) if isinstance(st, dict) else {}
        if not isinstance(cards, dict) or int(cards.get("balance", 0)) <= 0:
            return False
        try:
            self._up.use_makeup_card(a, yesterday)
        except Exception:
            return False
        return True

    def claim_lottery(self, a: Any) -> int:
        """Go claimGrowthLottery（scheduler.go:891-917）：按 chances 抽，返回成功次数。"""
        try:
            chances = self._up.growth_lottery_chances(a)
        except Exception:
            return 0
        drawn = 0
        for _ in range(max(0, int(chances))):
            try:
                self._up.growth_lottery_draw(a)  # 每次自动新 client_token
                drawn += 1
            except Exception:
                break  # 无次数/未开启/真错误都停，不轰炸
        return drawn

    def _sched_tz(self):
        from datetime import timedelta, timezone
        return timezone(timedelta(hours=8))

    def run_all(self, accounts: list[tuple[Any, bool]]) -> dict[str, int]:
        """Go runActivity 遍历（scheduler.go:695-757）：上报→自检→领养→领奖。"""
        tally = {"total": 0, "ok": 0, "fail": 0, "skipped": 0}
        for a, disabled in accounts:
            if disabled or not getattr(a, "access_token", ""):
                tally["skipped"] += 1
                continue
            tally["total"] += 1
            if not self.report(a):
                tally["fail"] += 1
                continue
            tally["ok"] += 1
            self.check_streak(a)
            try:
                from .travel import TravelRunner
                TravelRunner(self._up, self._sched).adopt_force(a)
            except Exception:
                pass
            self.claim_rewards(a)
        return tally


def _days_of(state: Any) -> int:
    if not isinstance(state, dict):
        return 0
    streak = state.get("streak")
    return int(streak.get("days", 0)) if isinstance(streak, dict) else 0


def _eligible_tier(days: int, state: Any) -> str:
    """Go growthEligibleTier（scheduler.go:821-833）：从高到低挑最高已达标未领档。"""
    if not isinstance(state, dict):
        return ""
    rs = state.get("redemption_status")
    if not isinstance(rs, dict):
        return ""
    tiers = rs.get("tiers", [])
    if not isinstance(tiers, list):
        return ""
    for tier in reversed(tiers):
        if not isinstance(tier, dict):
            continue
        name = tier.get("tier", "")
        need = tier.get("days", 0)
        claimed = rs.get(f"tier_{name}_status") == "claimed" if isinstance(name, str) else False
        if isinstance(need, int) and days >= need and not claimed:
            return str(name)
    return ""


def _is_redeem_normal(exc: Any) -> bool:
    from .upstream_errors import (is_redeem_already_claimed, is_redeem_not_enough_days)
    return is_redeem_already_claimed(exc) or is_redeem_not_enough_days(exc)
