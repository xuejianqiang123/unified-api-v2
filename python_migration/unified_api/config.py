"""对应 Go `internal/config` 的 Schedule 段（不是 internal/dbconfig）。

逐字对应 `internal/config/schedule.go`（226 行）。要点：

- Schedule 共 **21 个字段**（取证稿写“18”为笔误，Go 源码实为 21），
  dataclass 默认值即 Go 零值：nil slice→None、false、0、""。
- Normalize 原地改（对应指针接收者），校验顺序与错误文案逐字照抄。
- schedule_from_json 是迁移 spec 必须补的 glue：复现调用方
  “先 DefaultSchedule → json.Unmarshal 覆盖 → Normalize”链路，并区分
  “键缺席 / 显式 0 / 显式 null”三种语义（issue #49 的根因）。

  Go json.Unmarshal 的类型语义：
    - null → 非指针标量（bool/int/string）保持原值；slice 置 nil。
    - 键缺席 → 保持原值。
    - 显式 0 → 覆盖为 0（哨兵，normalize 不一律回落）。
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from typing import Any

__all__ = ["Schedule", "default_schedule", "normalize", "schedule_from_json"]

_HOUR_DEFAULTS = {
    "checkin_hours": [9, 21],
    "travel_hours": [9, 21],
    "activity_hours": [10],
    "keepalive_hours": [22],
    "school_hours": [12],
    "cat_hours": [1],
}

_HOUR_SWITCHES = (
    ("checkin_hours", "checkin_enabled"),
    ("travel_hours", "travel_enabled"),
    ("activity_hours", "activity_enabled"),
    ("keepalive_hours", "keepalive_enabled"),
    ("school_hours", "school_enabled"),
    ("cat_hours", "cat_enabled"),
)


@dataclass
class Schedule:
    """排程配置段；字段与 Go Schedule 的 json tag 一一对应。"""

    checkin_hours: list[int] | None = None
    travel_hours: list[int] | None = None
    activity_hours: list[int] | None = None
    keepalive_hours: list[int] | None = None
    school_hours: list[int] | None = None
    cat_hours: list[int] | None = None

    checkin_enabled: bool = False
    travel_enabled: bool = False
    activity_enabled: bool = False
    keepalive_enabled: bool = False
    school_enabled: bool = False
    cat_enabled: bool = False

    activity_report_count: int = 0
    account_delay_min_seconds: int = 0
    account_delay_max_seconds: int = 0
    random_delay_minutes: int = 0

    jitter_minutes: int = 0
    jitter_salt: str = ""
    ledger_file: str = ""

    retry_delay_minutes: int = 0
    retry_max_per_day: int = 0


def default_schedule() -> Schedule:
    """Go DefaultSchedule()：开关全 true、count=5、retry_max=1。"""
    s = Schedule()
    for name, hours in _HOUR_DEFAULTS.items():
        setattr(s, name, list(hours))
    for name in ("checkin_enabled", "travel_enabled", "activity_enabled",
                 "keepalive_enabled", "school_enabled", "cat_enabled"):
        setattr(s, name, True)
    s.activity_report_count = 5
    s.retry_max_per_day = 1
    return s


def normalize(s: Schedule) -> None:
    """原地归一化排程段（对应 Go `(*Schedule).Normalize()`）。

    校验顺序与错误文案逐字照抄 Go；第一个错误即抛出 ValueError。
    """
    for name, hours in _HOUR_DEFAULTS.items():
        if not getattr(s, name):
            setattr(s, name, list(hours))

    if s.activity_report_count <= 0:
        s.activity_report_count = 1

    if (s.account_delay_min_seconds < 0 or s.account_delay_max_seconds > 600
            or s.account_delay_max_seconds < s.account_delay_min_seconds):
        raise ValueError("schedule account delays require 0 <= min <= max <= 600 seconds")
    if s.random_delay_minutes < 0 or s.random_delay_minutes > 60:
        raise ValueError("schedule.random_delay_minutes must be between 0 and 60")
    if s.jitter_minutes < 0:
        raise ValueError(
            f"schedule.jitter_minutes: {s.jitter_minutes} 不得为负；0 = 关闭抖动（精确整点）"
        )
    if s.jitter_minutes > 1440:
        raise ValueError(
            f"schedule.jitter_minutes: {s.jitter_minutes} 过大（上限 1440 分钟 = 一天）；"
            "抖动窗口必须小于 24h，否则当天那次任务会被整体推到次日"
        )
    if s.retry_delay_minutes < 0:
        raise ValueError(
            f"schedule.retry_delay_minutes: {s.retry_delay_minutes} 不得为负；0 = 关闭当日失败重试"
        )
    if s.retry_delay_minutes > 1440:
        raise ValueError(
            f"schedule.retry_delay_minutes: {s.retry_delay_minutes} 过大（上限 1440 分钟 = 一天）；"
            "延迟 >= 24h 时重试必然跨到次日，会被判为 next_day 而不排期——当日失败重试只在本自然日内补跑"
        )
    if s.retry_max_per_day < 0:
        raise ValueError(
            f"schedule.retry_max_per_day: {s.retry_max_per_day} 不得为负；0 = 不允许重试"
            "（当日失败重试仍由 retry_delay_minutes 总开关控制）"
        )

    for hour_field, switch in _HOUR_SWITCHES:
        for h in getattr(s, hour_field) or []:
            if h < 0 or h > 23:
                raise ValueError(
                    f"schedule.{hour_field}: {h} 不是合法小时（0-23）；"
                    f"如要关闭该任务请设 schedule.{switch}=false"
                )


def schedule_from_json(obj: dict[str, Any] | None, base: Schedule | None = None) -> Schedule:
    """复现“先默认 → JSON 覆盖 → 可 Normalize”的 overlay helper。

    Args:
        obj: JSON 解码后的对象（键缺席即保持 base；显式 null 按 Go 类型语义处理）。
        base: 起始 Schedule；None 则用 default_schedule()。复制后覆盖，不改调用方对象。

    Returns:
        覆盖后的 Schedule（**未**自动 normalize；调用方按需显式调用 normalize）。

    注意：Go 调用方在 Unmarshal 后统一 Normalize，但本 helper 刻意不隐藏这一步，
    让 diff runner 能分别断言“键缺席保留默认 / 显式 0 哨兵 / null 回落”三种语义。
    """
    s = replace(base) if base is not None else default_schedule()
    if not obj:
        return s
    known = {f.name for f in fields(Schedule)}
    for key, value in obj.items():
        if key not in known:
            continue  # Go json.Unmarshal 忽略未知字段
        current = getattr(s, key)
        if isinstance(current, bool):
            # Go: null → 保持原值；显式 false/true → 覆盖。
            if isinstance(value, bool):
                setattr(s, key, value)
        elif isinstance(current, int):
            # Go: null → 保持原值；int64 字段要求整数（排除 bool）。
            if isinstance(value, int) and not isinstance(value, bool):
                setattr(s, key, value)
        elif isinstance(current, str):
            if isinstance(value, str):
                setattr(s, key, value)
        elif current is None or isinstance(current, list):
            # slice 字段：null → nil；数组 → 元素列表（Go 会做 int 校验）。
            if value is None:
                setattr(s, key, None)
            elif isinstance(value, list):
                setattr(s, key, list(value))
    return s
