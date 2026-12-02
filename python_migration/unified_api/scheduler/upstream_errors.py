"""调度器上游错误判定纯函数岛（Go upstream/*_test.go 幂等/正常态判据镜像）。

零 IO、零依赖注入：只吃 TaskError（或带 kind/status/msg 的对象）返回 bool。
从 Go 逐字对齐：
  - growth_reward.go:178-218 isErrMarker / IsRedeemAlreadyClaimed / IsRedeemNotEnoughDays /
    IsLotteryNoChance / IsLotteryDisabled
  - travel.go:155-166 IsBuddyTaskIncomplete
  - client.go:203-206 alreadyCheckinRule（"已签到"/"already"，matchFold）
  - growth_bonus.go:88-95 HeatmapDayScore
"""
from __future__ import annotations

from typing import Any

__all__ = [
    "is_already_checkin", "is_redeem_already_claimed", "is_redeem_not_enough_days",
    "is_lottery_no_chance", "is_lottery_disabled", "is_buddy_task_incomplete",
    "heatmap_day_score", "is_business_error",
]


def is_business_error(err: Any, status: int, *markers: str) -> bool:
    """Go isErrMarker（growth_reward.go:178-195）：仅认 HTTP status + msg 子串命中。

    网络层/解析层错误（无 status 属性或 status 不符）返回 False——不当作幂等正常态，
    避免停机补跑遇抖动误记为 already（Go client.go:1700-1708 同口径）。
    """
    if err is None:
        return False
    got_status = getattr(err, "status", None)
    if got_status != status:
        return False
    msg = str(getattr(err, "msg", "")).lower()
    return any(m.lower() in msg for m in markers)


def is_already_checkin(err: Any) -> bool:
    """Go IsAlreadyCheckin（client.go:1704-1708）：matchFold 命中「已签到」/「already」。"""
    if err is None or getattr(err, "status", None) is None:
        return False
    msg = str(getattr(err, "msg", "")).lower()
    return "已签到" in msg or "already" in msg


def is_redeem_already_claimed(err: Any) -> bool:
    """Go IsRedeemAlreadyClaimed（growth_reward.go:199-201）：409 + duplicate/已领取。"""
    return is_business_error(err, 409, "duplicate", "已领取")


def is_redeem_not_enough_days(err: Any) -> bool:
    """Go IsRedeemNotEnoughDays（growth_reward.go:205-207）：403 + 连续登录天数不足。"""
    return is_business_error(err, 403, "连续登录天数不足")


def is_lottery_no_chance(err: Any) -> bool:
    """Go IsLotteryNoChance（growth_reward.go:211-213）：400 + insufficient lottery chance balance。"""
    return is_business_error(err, 400, "insufficient lottery chance balance")


def is_lottery_disabled(err: Any) -> bool:
    """Go IsLotteryDisabled（growth_reward.go:216-218）：400 + lottery disabled。"""
    return is_business_error(err, 400, "lottery disabled")


def is_buddy_task_incomplete(err: Any) -> bool:
    """Go IsBuddyTaskIncomplete（travel.go:157-166）：400 + first_buddy task not completed yet。"""
    return is_business_error(err, 400, "first_buddy task not completed yet")


def heatmap_day_score(cells: list[dict[str, Any]], date: str) -> tuple[int, bool]:
    """Go HeatmapDayScore（growth_bonus.go:88-95）：date 前 10 位相等当日 score；无格返回 (0, False)。"""
    for cell in cells or []:
        d = cell.get("date", "")
        if isinstance(d, str) and len(d) >= 10 and d[:10] == date:
            score = cell.get("score", 0)
            return (score if isinstance(score, int) else 0), True
    return 0, False
