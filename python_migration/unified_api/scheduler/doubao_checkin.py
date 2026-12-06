"""ExtraCheckins：豆包签到（红线守卫版，与 scripts/wb2a_compensation/wb2a_compensate.py 逐条对齐）。

豆包签到红线（docs/调研/豆包签到反代失败根因.md，必须遵守）：
  1. 写请求只走 BrowserOnly sidecar /checkin（页面内 fetch），不逆向 a_bogus 签名；
  2. 先只读查 checked_in_today，确认未签才打一次；
  3. 写失败即停——当天不再对该账号发第二次写（失败写可能消耗当天签到资格）；
  4. 710010702 未根治，失败如实上报，不重试、不换姿势硬试。

**共用当日写尝试状态**（D5 决策）：脚本与调度器在过渡期可能并存（脚本退役前），
若各自维护内存态会双写同一账号、消耗两次签到资格。故当日写尝试闸（DayGate）落在
`state/write-attempts-YYYY-MM-DD.json`，两个调用方共用同一文件路径与同一 schema：
  {"doubao": {<账号>: {"at": <ts>, "outcome": <str>}}, "workbuddy": {...}}
脚本 wb2a_compensate.DayGate 的读写形态与此**逐字兼容**（过渡期零跳变）。

写后只读回查：只认官方详情 checked_in_today=true 才判 ok（Go「只认官方详情」）；
写 200 **不**等于签到成功——回读 false/未知 → confirming，绝不伪 ok。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, List, Optional

__all__ = [
    "DayGate",
    "DoubaoCheckin",
    "DoubaoOutcome",
    "ledger_row",
]

# Go checkin_campaign.go：detail 查询 / sidecar 唯一写路径。
DOUBAO_DETAIL_PATH = "/alice/ug/campaign/v3/detail/"
DOUBAO_SCENE = "daily_signin"
# 710010702：服务端拒签（签名/风控），根因未定位——绝不重试（可能消耗当天资格）。
REJECT_CODE = "710010702"


class DayGate:
    """当日「写已打过」幂等闸（跨进程持久，与 wb2a_compensate.DayGate 同文件同 schema）。

    为什么必须持久化：豆包红线第 3 条「写失败即停，当天不再打第二次」。内存版在
    进程重启后丢失 → 同一账号当天二次盲写 → 消耗两次签到资格（红线事故）。
    """

    def __init__(self, state_dir: str, *, now_fn: Callable[[], datetime] | None = None) -> None:
        self._state_dir = state_dir
        self._now = now_fn or datetime.now
        self.path = os.path.join(state_dir, "write-attempts-%s.json" % self._now().strftime("%Y-%m-%d"))
        self.data: dict = {"doubao": {}, "workbuddy": {}}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            for k in self.data:
                if isinstance(loaded.get(k), dict):
                    self.data[k] = loaded[k]
        except (OSError, ValueError):
            pass

    def attempted(self, surface: str, account: str) -> bool:
        return account in self.data.get(surface, {})

    def mark(self, surface: str, account: str, outcome: str) -> None:
        self.data.setdefault(surface, {})[account] = {
            "at": self._now().strftime("%Y-%m-%dT%H:%M:%S"),
            "outcome": outcome,
        }
        try:
            os.makedirs(self._state_dir, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            pass  # 闸写失败不影响签到动作本身（宁可下轮重复探测，不阻断）


class DoubaoOutcome:
    """一次豆包签到的结果分类（与 wb2a_compensate 日志文案同源）。"""
    OK = "ok"
    ALREADY = "already"
    NO_CAMPAIGN = "no_campaign"
    SKIPPED = "skipped"
    CONFIRMING = "confirming"
    FAIL = "fail"


class DoubaoCheckin:
    """豆包签到红线守卫链。依赖注入：detail_fn（只读）/ checkin_fn（sidecar 唯一写）/ gate。"""

    def __init__(self, *, detail_fn: Callable[[str], tuple[Optional[dict], str]],
                 checkin_fn: Callable[[str], tuple[str, str]],
                 gate: DayGate, log: Callable[[str], None] | None = None) -> None:
        self._detail = detail_fn
        self._checkin = checkin_fn
        self._gate = gate
        self._log = log or (lambda m: None)

    def run_one(self, name: str, cookie: str, *, has_mstoken: bool = True) -> tuple[str, str]:
        """对单账号走完整红线链，返回 (outcome, detail)。

        红线顺序（wb2a_compensate.run_checkin_doubao 逐条对齐）：
          只读 detail → has_sign? → checked_in? → 当日闸? → msToken? → 写一次 → 回读确认。
        """
        if not cookie:
            return DoubaoOutcome.SKIPPED, "no cookie"

        # 红线第 1 步：先只读查 checked_in_today（详情读失败 → 不写，绝不盲签）。
        st, err = self._detail(cookie)
        if st is None:
            detail = "detail read failed, skip write (no blind checkin): " + err
            self._log(detail)
            return DoubaoOutcome.SKIPPED, detail
        if not st.get("has_sign"):
            self._log("no daily_signin task in detail")
            return DoubaoOutcome.NO_CAMPAIGN, "no daily_signin task in detail"
        if st.get("checked_in"):
            self._log("checked_in_today=true (read guard)")
            return DoubaoOutcome.ALREADY, "checked_in_today=true (read guard)"

        # 红线第 3 步：当日写尝试幂等闸——打过一次（无论成败）今天就不再打。
        if self._gate.attempted("doubao", name):
            prev = self._gate.data["doubao"][name]
            detail = ("write already attempted today at %s outcome=%s (fail-stop, no blind retry)"
                      % (prev.get("at"), prev.get("outcome")))
            self._log(detail)
            return DoubaoOutcome.SKIPPED, detail

        # Go 同款前置：cookie 缺 msToken 时拒写（缺签名上下文，写了必 710010702）。
        if not has_mstoken:
            self._log("cookie missing msToken, refuse write")
            return DoubaoOutcome.SKIPPED, "cookie missing msToken, refuse write"

        # 唯一写路径：sidecar 页面内 fetch。写已发出 → 无论结果当日不再打第二次。
        outcome, detail = self._checkin(cookie)
        self._gate.mark("doubao", name, outcome)

        if outcome == DoubaoOutcome.FAIL:
            return DoubaoOutcome.FAIL, detail

        # 写后只读回查（只认官方详情 checked_in_today）：写 200 ≠ 签到成功。
        st2, err2 = self._detail(cookie)
        if st2 is None:
            detail2 = "write submitted, read-back failed: " + err2
            self._log(detail2)
            return DoubaoOutcome.CONFIRMING, detail2
        if st2.get("checked_in"):
            self._log("checked_in_today=true after write")
            return DoubaoOutcome.OK, "checked_in_today=true after write"
        detail2 = "write submitted, detail not yet checked_in"
        self._log(detail2)
        return DoubaoOutcome.CONFIRMING, detail2


def _scan_field(detail: str, key: str, *, digits: bool) -> str:
    """key= 后取值：wb2a _doubaoLedgerRow 同名正则的逐例等价扫描（不引 re）。

    语义与 re.search 完全一致：自左向右找首个 key= 后能取到值的出现位置——
    紧邻至少 1 个字符才成立（digits=True 须为十进制数字（\\d+ 语义）；否则为
    非空白字符（\\S+ 语义，贪婪取到空白/串尾））；首个出现位置取值失败（紧邻
    空白或串尾）则续找下一处 key=。全部失败返回 ""。
    例：'days=3 reward=' → days='3'、reward=''（空尾不匹配，行省 reward 键）。
    """
    s = detail or ""
    token = key + "="
    i = 0
    while True:
        j = s.find(token, i)
        if j < 0:
            return ""
        k = j + len(token)
        m = k
        while m < len(s):
            ch = s[m]
            if (ch.isdecimal() if digits else not ch.isspace()):
                m += 1
            else:
                break
        if m > k:
            return s[k:m]
        i = j + 1


def ledger_row(name: str, outcome: str, detail: str, *,
               now: datetime | None = None,
               reward: Optional[str] = None,
               days: Optional[int] = None) -> dict[str, Any]:
    """Go _doubaoLedgerRow（wb2a_compensate.py:696）逐字映射：outcome → 流水 status。

    outcome∈(ok/already/no_campaign)→同名；confirming→error；confirmed→ok；
    其余（fail/skipped/其它）→error。reward/days 从 detail 解析（_scan_field：
    wb2a 同名正则 reward=(\\S+)、days=(\\d+) 的逐例等价扫描），显式传参优先。
    行键 name/status/message/ts + reward?/days?（omitempty）。
    """
    _STATUS_MAP = {
        "ok": "ok", "already": "already", "no_campaign": "no_campaign",
        "confirming": "error", "confirmed": "ok",
    }
    status = _STATUS_MAP.get(outcome, "error")
    row: dict[str, Any] = {"name": name, "status": status, "message": detail}
    if reward is None:
        reward = _scan_field(detail, "reward", digits=False)
    if days is None:
        days = int(_scan_field(detail, "days", digits=True) or 0)
    if reward:
        row["reward"] = reward
    if days:
        row["days"] = days
    row["ts"] = int((now or datetime.now()).timestamp())
    return row


def make_extra_checkin(runner: DoubaoCheckin, accounts: List[dict],
                       row_fn: Callable[[dict], None] | None = None) -> Callable[[], List[Any]]:
    """供 CheckinRunner.extras 注入：每个豆包账号出一个 CheckinOutcome。

    status 映射：ok/already → 同名；no_campaign/skipped → skipped（无活动/守卫跳过）；
    confirming → fail（写已发但未确认，警示而非伪 ok）；fail → fail。
    row_fn（D5）：每账号必写一行流水（wb2a 每分支写账保真），行由 ledger_row() 映射。
    """
    def _run() -> List[Any]:
        from .checkin import (
            ALREADY, FAIL, OK, SKIPPED, CheckinOutcome,
        )
        out: List[Any] = []
        for item in accounts:
            name = item.get("name") or "unnamed"
            outcome, detail = runner.run_one(
                name, item.get("cookie") or "",
                has_mstoken=bool(item.get("has_mstoken", True)),
            )
            oc = CheckinOutcome(uid="doubao:" + name, nickname=name)
            if outcome == DoubaoOutcome.OK:
                oc.status = OK
                oc.detail = detail
            elif outcome == DoubaoOutcome.ALREADY:
                oc.status = ALREADY
                oc.detail = detail
            elif outcome in (DoubaoOutcome.NO_CAMPAIGN, DoubaoOutcome.SKIPPED):
                oc.status = SKIPPED
                oc.detail = detail
            else:  # confirming / fail
                oc.status = FAIL
                oc.detail = detail
            out.append(oc)
            if row_fn is not None:
                row_fn(ledger_row(name, outcome, detail))
        return out
    return _run
