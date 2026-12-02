"""L8 当日积分预算闸契约测试（Go internal/server/budget_test.go 十三条镜像）。

核心不变量（与 Go 测试文件头逐条对齐）：
1. 缺省关闭：limit <= 0 永远放行，行为与引入前逐字一致；
2. 判据是**严格小于**：used == limit 即已到顶，不再放行；
3. 只统计观测到的扣费：缺失≠0；负值不倒扣（倒扣会把已关上的闸重新打开）；
4. 跨 CST 自然日归零，日界按固定 +8 偏移；
5. 429 文案带用量与上限（运维要能看离阈值多远）；
6. 拒绝次数可观测（区分「预算挡的」与「账号全挂了」）。

闸先于 body / done() 记账 / /status 透出属整链接线，归 test_l8_gateway.py。
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import budget  # noqa: E402


def _b(limit: float) -> budget.DailyBudget:
    return budget.DailyBudget(limit)


# ---------------------------------------------------------------- 关闭态


def test_disabled_always_admits_and_accumulates():
    """limit=0 = 「不限」哨兵：永远放行；仍累计用量（观察模式先看真实日耗再定阈值）。"""
    b = _b(0)
    for i in range(100):
        b.add(1000, True)  # 即使用量远超任何想象的值
        assert b.admit(), f"第 {i} 次：关闭态必须永远放行"
    used, limit, rejected = b.snapshot()
    assert used > 0, "关闭态仍应累计用量——运维要能用观察模式跑几天再定阈值"
    assert limit == 0
    assert rejected == 0, "关闭态不应记拒绝"


def test_disabled_negative_limit_also_closed():
    """limit < 0 同样关闭（配置侧已拒负值，此处是闸自身的兜底语义）。"""
    b = _b(-5)
    assert b.admit()
    b.add(100, True)
    assert b.admit()
    _, limit, rejected = b.snapshot()
    assert limit == -5 and rejected == 0


# ---------------------------------------------------------------- 严格小于


def test_strictly_less_than_limit():
    """判据是 used < limit：刚好到顶就不再放行（used == limit 已经到顶）。"""
    b = _b(10)
    b.add(9.99, True)
    assert b.admit(), "9.99 < 10 应放行"
    b.add(0.01, True)  # used 恰好 10
    assert not b.admit(), "used == limit 已经到顶，不得放行（判据必须是严格小于）"
    _, _, rejected = b.snapshot()
    assert rejected == 1


def test_rejected_counts_every_refusal():
    """每次拒绝都计数——运维要能回答「今天挡了多少次」。"""
    b = _b(1)
    b.add(1, True)
    for _ in range(3):
        assert not b.admit()
    _, _, rejected = b.snapshot()
    assert rejected == 3


# ---------------------------------------------------------------- 观测纪律


def test_ignores_unobserved_credit():
    """上游没给 credit 时不计数。把「缺观测」当 0 会让用量涨不上去、闸永远不触发。"""
    b = _b(10)
    b.add(100, False)  # 观测缺失
    used, _, _ = b.snapshot()
    assert used == 0, f"未观测到的扣费不得计入, used={used}"
    assert b.admit(), "用量仍为 0，应放行"
    # 对照组：同样是 100，但这次有观测 → 必须计入并触发拒绝。
    b.add(100, True)
    assert not b.admit(), "有观测的 100 ≥ 10 应拒绝"


def test_ignores_negative_credit():
    """上游字段异常给负值时宁可少算，也不倒扣——倒扣会把已经关上的闸重新打开。"""
    b = _b(10)
    b.add(10, True)
    assert not b.admit(), "precondition: 应已到顶"
    b.add(-100, True)  # 异常负值
    assert not b.admit(), "负值不得倒扣当日用量、不得把闸重新打开"
    used, _, _ = b.snapshot()
    assert used == 10, f"used={used} want 10（负值应被忽略）"


# ---------------------------------------------------------------- CST 日界


def test_resets_on_new_cst_day():
    """跨日归零：用量与拒绝次数都要清（白盒把 day 拨到过去触发惰性滚动）。"""
    b = _b(10)
    b.add(10, True)
    b.admit()  # 记一次拒绝
    used, _, rejected = b.snapshot()
    assert used == 10 and rejected == 1, f"precondition: used={used} rejected={rejected}"

    with b._lock:  # noqa: SLF001 —— 白盒拨钟（Go budget_test 同款 b.day 直改）
        b.day = "2000-01-01"  # 假装计数停留在很久以前

    used, _, rejected = b.snapshot()
    assert used == 0, "跨日应归零"
    assert rejected == 0, "跨日应清拒绝计数"
    assert b.admit(), "归零后应重新放行"
    # 且新一天的用量从零起算（不是把昨天的值加回来）
    b.add(3, True)
    used, _, _ = b.snapshot()
    assert used == 3, f"新一日用量 used={used} want 3"


def test_add_rolls_day_even_without_observation():
    """无观测的 add 照常滚日——否则跨天后第一条无 credit 的请求不触发重置，
    计数会一直挂在昨天。"""
    b = _b(10)
    b.add(10, True)
    with b._lock:  # noqa: SLF001
        b.day = "2000-01-01"
    b.add(0.0, False)  # 无观测：不累加，但要滚日
    assert b.day != "2000-01-01", "无观测的访问也必须触发跨日归零"
    used, _, _ = b.snapshot()
    assert used == 0


def test_cst_day_uses_fixed_plus8():
    """日界按固定 +8 偏移算。23:30 UTC 已经是次日 07:30 CST——用 UTC 算日界会在错误时刻重置。"""
    utc = datetime(2026, 1, 1, 23, 30, tzinfo=timezone.utc)
    assert budget.cst_day(utc) == "2026-01-02", "cst_day(23:30 UTC) 应为次日（CST = UTC+8）"
    # 另一侧边界：15:59 UTC = 23:59 CST 仍是当日；16:00 UTC = 次日 00:00 CST
    assert budget.cst_day(datetime(2026, 1, 1, 15, 59, tzinfo=timezone.utc)) == "2026-01-01"
    assert budget.cst_day(datetime(2026, 1, 1, 16, 0, tzinfo=timezone.utc)) == "2026-01-02", \
        "16:00 UTC = CST 零点，应翻日"


def test_cst_day_naive_datetime_treated_as_utc():
    """裸 datetime 按 UTC 解释（与 Go 传 UTC 时刻同口径，不编造本地时区）。"""
    naive = datetime(2026, 1, 1, 23, 30)
    assert budget.cst_day(naive) == "2026-01-02"


# ---------------------------------------------------------------- 429 文案


def test_exhausted_message_go_verbatim():
    """Go handler.go:534 fmt.Sprintf 逐字：'daily credit budget exhausted (used %.2f of %.2f, resets at 00:00 CST)'。"""
    msg = budget.exhausted_message(5.0, 5.0)
    assert msg == ("daily credit budget exhausted (used 5.00 of 5.00, "
                   "resets at 00:00 CST)")


def test_exhausted_message_carries_amounts():
    """错误文案要带用量与上限，否则运维只知道被拒、不知道离阈值多远。"""
    msg = budget.exhausted_message(7.25, 42.0)
    assert "7.25" in msg and "42.00" in msg
    assert "00:00 CST" in msg
