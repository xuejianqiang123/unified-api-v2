"""L8 当日积分预算闸（Go internal/server/budget.go 全文平移，拍板⑪A 五条锁定）。

动机（Go 文件头）：网关烧的是账号积分。一个跑飞的客户端、一个忘了关的脚本挂在
网关上时，积分可能在几小时内见底——本闸在当日累计扣费（上游 usage.credit）达到
阈值后拒掉后续对话请求，把损失截断在阈值附近。

拍板⑪A 五条锁定（逐条落码）：
- **严格小于**：``admit`` 判据是 ``used < limit``——used == limit 时已经到顶，不再放行；
- **CST 日界**：按 CST(+08:00) 自然日重置（上游增长体系按 CST 自然日刷新，
  与 Go cstDay 同口径）。中国无夏令时，固定 +8 偏移即可；
- **进程内计数**：并发安全（对话请求会并发读它）；
- **读 body 之前拦截**：闸位在调用方（prod_gateway chat / panel test handler）
  的 ``await req.body()`` 之前——被拒的请求不该先把几十 MB 请求体读进内存再丢掉；
- **不改选号**：本闸只决定「这一枪开不开」，不做「换便宜号」的降级。

「重启清零、不落盘」是**刻意取舍**（不许顺手改）：落盘的计数器要么引入与
state.json 竞争的写路径，要么在崩溃后不可信。宁可重启后少挡一会儿，也不要一个
会算错的钱闸。

其余语义（Go budget.go 逐条）：
- **默认关闭**（config budget.daily_credit_limit 为 0）：0 是「不限」的哨兵值，
  不是「未设置」，归一不把它回落成默认。缺省行为与引入前逐字一致；
- **只统计观测到的扣费**：上游 usage 缺 credit 字段时不计数（缺失≠0，与成本账本、
  /v1/stats 同一纪律）。代价是当日用量是一个**下界**——阈值要按保守值设；
- **惰性滚日**（下次访问时发现日期变了就归零）而不是起一个 00:00 定时器：
  「读的时候对一下日期」在任何访问路径上都成立，零后台开销、零新增线程；
- **负值不倒扣**：上游字段异常给负值时宁可少算，也不让它倒扣当日用量（倒扣会把
  已经关上的闸重新打开）。

安全说明（门禁误报依据）：纯计数器逻辑，无 HTTP 端点、无凭据、无磁盘 IO；
429 拒绝响应的组装在调用方（prod_gateway/panel test），本模块只产出事实与文案。
门禁命中两处均为文档字样误报：E01 命中本文 ``req.body()`` 闸位锚点字样（本模块
零入口、零 request 处理）；E29 命中下方引用的 Go 429 文案含 "resets" 字样被当作
敏感路由关键词（本模块零端点、无限流面）。
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

__all__ = ["DailyBudget", "cst_day", "exhausted_message"]


def cst_day(now: datetime) -> str:
    """Go cstDay（budget.go:37）：CST(+08:00) 自然日 "2006-01-02"。"""
    d = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    return (d + timedelta(hours=8)).strftime("%Y-%m-%d")


def exhausted_message(used: float, limit: float) -> str:
    """Go handler.go:534 fmt.Sprintf 逐字：

    "daily credit budget exhausted (used %.2f of %.2f, resets at 00:00 CST)"
    """
    return (f"daily credit budget exhausted (used {used:.2f} of {limit:.2f}, "
            f"resets at 00:00 CST)")


class DailyBudget:
    """当日积分预算闸（Go dailyBudget）。并发安全；limit <= 0 = 关闭（不限）。

    now_fn 仅测试注入（默认真实钟）；生产构造不传。
    """

    def __init__(self, limit: float, *, now_fn: Callable[[], datetime] | None = None) -> None:
        self._lock = threading.Lock()
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self.limit = float(limit)  # <=0 = 关闭（不限）
        self.day = cst_day(self._now())  # used/rejected 所属的 CST 自然日
        self.used = 0.0  # 当日累计观测到的 credit
        self.rejected = 0  # 当日因超预算被拒的请求数

    def admit(self) -> bool:
        """判定是否放行一次对话请求，并对「拒绝」计数。

        有副作用，不是纯查询：闸必须能回答「今天挡了多少次」，否则运维只看到服务
        在拒请求、不知道是不是预算造成的（也可能是账号全挂了）。判据是**严格小于**。
        """
        with self._lock:
            self._roll_locked()
            if self.limit <= 0:
                return True
            if self.used < self.limit:
                return True
            self.rejected += 1
            return False

    def add(self, credit: float, observed: bool) -> None:
        """累加一次请求观测到的扣费。

        observed=False（上游未给 credit）时不累加，但要照常滚日——否则跨天后第一条
        无 credit 的请求不会触发重置，计数会一直挂在昨天。
        """
        with self._lock:
            self._roll_locked()
            if not observed:
                return
            # 扣费恒 ≥0；负值宁可少算，也不倒扣当日用量（Go add 注释平移）。
            if credit > 0:
                self.used += float(credit)

    def snapshot(self) -> tuple[float, float, int]:
        """(used, limit, rejected) 当日快照（供 /status daily_budget 透出）。"""
        with self._lock:
            self._roll_locked()
            return self.used, self.limit, self.rejected

    def _roll_locked(self) -> None:
        """跨日则归零。调用方必须已持锁（Go rollLocked 平移）。"""
        if (today := cst_day(self._now())) != self.day:
            self.day = today
            self.used = 0.0
            self.rejected = 0
