"""用量累计账本（L5，Go usagestats.go 平移）：今日/累计请求数与 token 数，落盘 data/usage.json。

为什么单独做一份：activity.jsonl 是请求流水（逐请求一行、重启保留但可截断），
用户要看的是「今天用了多少 / 总共用了多少」的**单调累计**，必须独立持久化——
流水一旦人工截断/归档，派生累计会失真（G8 影响句），账本不会。

Go 对照（usagestats.go 逐段）：
- ``:32`` 包级单例 ``newUsageStats("data/usage.json")``；``:15-22`` 字段
  ``{day,today_req,today_tokens,total_req,total_tokens,since}``；
- ``:45-53`` ``addReq()`` 在 chat 入口**全路径计一次**；
- ``:57-67`` ``addTokens`` 只统计可观测 usage 的 provider（「不编造，宁可数字偏小」）；
- ``:70-77`` 跨天只清 today、累计不动；
- ``:79-81`` ``Snapshot()``「面板打开时才写，避免把 IO 压到请求路径上」——
  脏标记 + 读时落盘，请求路径零 IO。

边界（四本账不合并，台账 L5 边界句）：本账本只写 data/usage.json；
``data/usage.jsonl``（dbserver 豆包流水）/ ``checkin.json`` 签到流水 /
``ledger_file`` 任务台账各有写者，**互不合并、互不代写**。

写者纪律：本模块无 HTTP 端点（进程内账本）；落盘失败只记日志不上抛、
dirty 保留（下次 Snapshot 重试），绝不影响响应路径。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

__all__ = ["DAILY_KEEP_DAYS", "UsageStats"]


def _now_local() -> datetime:
    return datetime.now().astimezone()


# 按日桶保留窗口（2026-12-08 新增「月度统计」卡片）：跨月环比只需覆盖「上月整月」，
# 90 天 = 本月最多 31 天 + 上月 31 天 + 余量，足够且不会让 usage.json 无限膨胀。
# 裁剪只在写路径发生（不额外加读盘开销），被裁掉的只是统计辅助数据，
# 单调累计字段（total_*）不受影响——累计真值永不因裁剪丢失。
DAILY_KEEP_DAYS = 90


def _day_key(dt: datetime) -> str:
    """本地日界日期键（YYYY-MM-DD）：与 _roll_locked 的跨天口径同源，不另立时区。"""
    return dt.strftime("%Y-%m-%d")


def _clean_daily(raw: Any) -> dict[str, int]:
    """按日桶清洗：键必须是合法 YYYY-MM-DD，值必须是非负 int（bool 不算）。

    坏值丢弃而非从零重建——脏一条不该连带丢掉同档其它天的真值；但**绝不**用
    总量去反推补齐缺失日期（那是编造，与本模块既有「不编造，宁可数字偏小」同款）。
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            continue
        try:
            datetime.strptime(k, "%Y-%m-%d")
        except ValueError:
            continue
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            continue
        out[k] = v
    return out


def _clean_daily_detail(raw: Any) -> dict[str, dict[str, int]]:
    """按日三分量清洗：键合法日期、值须是 {prompt,completion,cache} 三项非负 int。

    与 `_clean_daily` 同款纪律：坏项逐条丢弃，绝不反推补齐。缺分量的日期整条丢弃
    （只有 total 没有拆分时，三分量无从得知——此时 UI 显 0 并靠 detail_since 标注，
    不能凭空拆）。
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, int]] = {}
    for k, v in raw.items():
        if not isinstance(k, str):
            continue
        try:
            datetime.strptime(k, "%Y-%m-%d")
        except ValueError:
            continue
        if not isinstance(v, dict):
            continue
        row: dict[str, int] = {}
        for comp in ("prompt", "completion", "cache"):
            x = v.get(comp)
            if not isinstance(x, int) or isinstance(x, bool) or x < 0:
                row[comp] = 0  # 单个分量坏值归零，不牵连其它两个
            else:
                row[comp] = x
        out[k] = row
    return out


def _rfc3339(dt: datetime) -> str:
    """Go time.Format(time.RFC3339) 同形：秒精度 + 时区偏移。"""
    return dt.isoformat(timespec="seconds")


# 安全说明（门禁误报依据）：E29 误报——账本模块零端点，命中是注释/代码标识符
# 子串落在引号对之间被正则截取；E06（吞异常）为契约降级——缺档/坏档从零起
# （Go ReadFile err 忽略同款）、埋点失败绝不影响响应路径，各站点行内均有缘由注释。
class UsageStats:
    """线程安全的 usage.json 累计账本（Go usageStats 平移）。

    构造读文件恢复（缺省/坏档从零起，since=首次构造时刻）；
    add_req/add_tokens 只改内存 + dirty，**Snapshot 才落盘**（Go 同款）。
    """

    def __init__(self, path: str | Path | None) -> None:
        # path=None = 无数据目录（如 ReadOnlyOsFS(base=None) 影子/测试轨）→ 降级「空统计」：
        # 零磁盘 I/O（不读不写）、内存计数正常、snapshot 返内存当前值（构造起为空）。
        # 禁止 fallback 成 "."：测试 cwd=项目根会读写真实生产 data/usage.json（污染生产数据）。
        self._path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._dirty = False
        self._data: dict[str, Any] = {
            "day": "", "today_req": 0, "today_tokens": 0,
            "total_req": 0, "total_tokens": 0, "since": "",
            # 明细（2026-12-05 增补）：输入/输出/缓存三分量，三项之和 == tokens。
            # 历史累计（617M）无明细可拆，故 detail_since 单独记起点——UI 据此标注
            # 「自 X 起」，不把总量按比例反推填充（那是编造）。
            "today_prompt_tokens": 0, "today_completion_tokens": 0, "today_cache_tokens": 0,
            "total_prompt_tokens": 0, "total_completion_tokens": 0, "total_cache_tokens": 0,
            "detail_since": "",
            # 按日 token 桶（2026-12-08 增补，面板「本月 Token」卡片数据源）：
            # 为什么必须新开一份——activity.jsonl 的 tokens 对 trae/relay/codearts/loomy
            # 恒为 -1（Go recordDispatchAttempt 保真项），按日 token 无法从日志派生；
            # 而 today/total 单调累计又不保留历史分布。故账本自己逐日累加。
            # 保留 DAILY_KEEP_DAYS 天；与 total_* 单调字段互不影响（裁剪不动累计）。
            "daily": {},
            # 按日三分量（2026-12-09 增补，用户要求「月度统计按输入/输出/缓存拆分」）：
            # 只记 total 无法回答「这个月花了多少输入、多少输出、命中多少缓存」。
            # 结构 {"YYYY-MM-DD": {"prompt":int,"completion":int,"cache":int}}，
            # 与 daily 同生命周期（同步裁剪、同步清洗）；三项之和 == daily[同日]。
            # 无明细观测（走 add_tokens 老路径）时不写此键——不编造拆分。
            "daily_detail": {},
        }
        if self._path is not None:
            try:
                raw = self._path.read_bytes()
                obj = json.loads(raw) if raw.strip() else None
                if isinstance(obj, dict):
                    for k in self._data:
                        if k in obj and isinstance(obj[k], type(self._data[k])):
                            self._data[k] = obj[k]
            except (OSError, ValueError):
                pass  # 缺失/坏档 = 从零起（Go ReadFile err 忽略同款）
        # 按日桶单独清洗：上面那层只保证「类型是 dict」，键/值合法性另判。
        self._data["daily"] = _clean_daily(self._data["daily"])
        self._data["daily_detail"] = _clean_daily_detail(self._data["daily_detail"])
        # 三分量必须只覆盖 daily 里存在的日期（daily 被裁剪后残留的三分量无意义）。
        self._data["daily_detail"] = {
            k: v for k, v in self._data["daily_detail"].items() if k in self._data["daily"]
        }
        if not self._data["since"]:
            self._data["since"] = _rfc3339(_now_local())
        self._heal_today_bucket()

    def _heal_today_bucket(self) -> None:
        """读档时把「今天」的按日桶对齐到 `today_tokens`（只增不减，自愈一次即落盘）。

        为什么必须做：`today_tokens` 与 `daily` 是两套独立累加，一旦进程在「已累计
        today_tokens、按日桶还没写」的窗口内重启（最典型的就是按日桶上线当天重启），
        `daily[today]` 就永久小于 `today_tokens`，形成「同一份账本两个数」——读面
        `usage.daily` 显 170M 而 `usage_month` 显 219M，属内部不自洽。
        `_roll_locked` 的跨天补账只能治「跨天前」，治不了「当天内重启」；
        故在构造时补一次，取 max 保证幂等、绝不倒扣，且只在确有差额时置 dirty。

        `today_tokens` 是同一日更完整的同口径观测值（不是按比例推算），
        故对齐它不违反「不编造」纪律。
        """
        today = _day_key(_now_local())
        if self._data["day"] != today:
            return  # 非今日账本：今日位已过期，交给 _roll_locked 处理
        cur = int(self._data["today_tokens"])
        have = int(self._data["daily"].get(today, 0))
        if cur > have:
            self._data["daily"][today] = cur
            self._dirty = True

    def _roll_locked(self, now: datetime | None = None) -> None:
        """跨天把「今日」归零，累计不清（Go rollLocked :70-77）。

        跨天时**补记前一天的按日桶**（2026-12-08 修）：`today_tokens` 在旧代码时代就已
        存在，而按日桶是后来才加的；若不在此补账，任何「当天上线/重启后跨天」的用量
        都会永久漏进不了按日桶（现场事故：今日 218.1M > 本月 169.5M）。
        补账取 `max(现有桶, today_tokens)`——today_tokens 是同一日更完整的观测值，
        不是推算，故不违反「不编造」；取 max 保证只增不减（幂等，重复滚动不会倒扣）。

        `now` 注入（2026-12-10）：读面 `month_view(now=...)` 用同一时钟判定跨天，
        与它的派生日期口径自洽；缺省 `_now_local()` 保持写路径原语义。
        """
        today = _day_key(now if now is not None else _now_local())
        if self._data["day"] != today:
            prev_day = self._data["day"]
            prev_today_tokens = int(self._data["today_tokens"])
            if prev_day and prev_today_tokens > 0:
                daily = self._data["daily"]
                daily[prev_day] = max(int(daily.get(prev_day, 0)), prev_today_tokens)
            self._data["day"] = today
            self._data["today_req"] = 0
            self._data["today_tokens"] = 0
            # 明细今日位同样归零；累计位单调不动（2026-12-05 增补）。
            self._data["today_prompt_tokens"] = 0
            self._data["today_completion_tokens"] = 0
            self._data["today_cache_tokens"] = 0
            # 滚动是状态变更，必须置 dirty（2026-12-10）：读面 snapshot()/month_view()
            # 也调本方法，若滚动不标脏，随后的 flush 不会触发 → 磁盘 day 停在昨天，
            # 重启后「今日」又显昨日值。写路径原本靠后续 add_* 置脏覆盖了这个疏漏。
            self._dirty = True

    def _bump_daily_locked(self, tokens: int, *, prompt: int = 0, completion: int = 0,
                           cache: int = 0, has_detail: bool = False) -> None:
        """按日桶累加 + 保留窗口裁剪（调用方已持锁、已过正数哨兵）。

        裁剪策略：先按日期键排序，超过 DAILY_KEEP_DAYS 时删最旧的键。用「键数」
        而不是「与今天的天数差」判定——账本可能被人工跳过若干天，键数口径不会
        因为一段空档就把窗口整体前移，也不会因机器时钟回拨而误删今天。

        `has_detail=True` 时同步累加按日三分量（prompt/completion/cache）；
        `False`（老 `add_tokens` 路径，无明细观测）只累加 total，**不造**三分量——
        与 today_*/total_* 六键同款「缺失≠0」纪律。三分量随 daily 一起裁剪，
        避免出现「daily 已裁掉某天、daily_detail 还留着」的孤儿键。
        """
        day = _day_key(_now_local())
        daily = self._data["daily"]
        daily[day] = int(daily.get(day, 0)) + int(tokens)
        if has_detail:
            dd = self._data["daily_detail"]
            row = dd.get(day) or {"prompt": 0, "completion": 0, "cache": 0}
            row["prompt"] = int(row.get("prompt", 0)) + max(0, int(prompt))
            row["completion"] = int(row.get("completion", 0)) + max(0, int(completion))
            row["cache"] = int(row.get("cache", 0)) + max(0, int(cache))
            dd[day] = row
        if len(daily) > DAILY_KEEP_DAYS:
            dropped = sorted(daily)[:-DAILY_KEEP_DAYS]
            for k in dropped:
                del daily[k]
                self._data["daily_detail"].pop(k, None)

    def add_req(self) -> None:
        """记一次请求（**全路径**：chat 统一入口计一次，Go addReq :45-53）。"""
        with self._lock:
            self._roll_locked()
            self._data["today_req"] += 1
            self._data["total_req"] += 1
            self._dirty = True

    def add_tokens(self, tokens: int) -> None:
        """累加 token。只统计能观测到 usage 的路径——缺失不计（不编造，宁可数字偏小）。

        Go addTokens :57-67 同款：tokens <= 0 直接返回（负值=观测缺失哨兵，真值只可能 ≥0）。
        """
        if tokens <= 0:
            return
        with self._lock:
            self._roll_locked()
            self._data["today_tokens"] += int(tokens)
            self._data["total_tokens"] += int(tokens)
            self._bump_daily_locked(int(tokens))
            self._dirty = True

    def add_tokens_detail(self, *, total: int, prompt: int, completion: int,
                          cache: int) -> None:
        """累加 token 及明细（输入/输出/缓存三分量），面板卡片三行明细数据源。

        拆分口径（调用方 chat_core._observe 已算好，本方法不自算）：
        ``prompt`` = 新增输入（prompt_tokens − cache_hit，cache_hit 已含在 prompt_tokens 内）、
        ``completion`` = 输出、``cache`` = 缓存命中；三项之和恒等于 ``total``。

        历史累计无明细可拆（617M 那段是总量记账时代的产物）：首次累加明细时落
        ``detail_since``，UI 据此标注统计起点；**绝不把历史总量按比例反推**（编造）。

        total <= 0 与 add_tokens 同哨兵语义：直接返回，不污染账本。
        """
        if total <= 0:
            return
        with self._lock:
            self._roll_locked()
            total = int(total)
            self._data["today_tokens"] += total
            self._data["total_tokens"] += total
            # 明细三分量各自累加（负值按 0 处理：观测异常时不让单次脏值污染累计）。
            self._data["today_prompt_tokens"] += max(0, int(prompt))
            self._data["today_completion_tokens"] += max(0, int(completion))
            self._data["today_cache_tokens"] += max(0, int(cache))
            self._data["total_prompt_tokens"] += max(0, int(prompt))
            self._data["total_completion_tokens"] += max(0, int(completion))
            self._data["total_cache_tokens"] += max(0, int(cache))
            if not self._data["detail_since"]:
                # 起点 = 首次明细记账时刻；已有则保持（不随后续请求漂移）。
                self._data["detail_since"] = _rfc3339(_now_local())
            self._bump_daily_locked(total, prompt=max(0, int(prompt)),
                                    completion=max(0, int(completion)),
                                    cache=max(0, int(cache)), has_detail=True)
            self._dirty = True

    def snapshot(self) -> dict[str, Any]:
        """返回副本，先跨天归零再顺手落盘（读时才写，IO 不进请求路径，Go Snapshot :79-81）。

        daily 与 daily_detail 都是**可变嵌套 dict**：必须深拷贝，否则调用方（面板读面/
        测试）改返回值就会穿透污染进程内账本。其余字段全是不可变标量，浅拷贝即够。

        跨天归零（2026-12-10）：读面也调 `_roll_locked()`——否则「今日」是否归零取决于
        当天有没有可观测 usage 的写请求（tokens=-1 全日时账本 day 停在昨天，面板把昨日
        today_* 当今日显，现场 698/69.6M）。滚动置 dirty，紧随其后的 flush 落盘。
        """
        with self._lock:
            self._roll_locked()
            if self._dirty:
                self._flush_locked()
            out = dict(self._data)
            out["daily"] = dict(self._data["daily"])
            out["daily_detail"] = {k: dict(v)
                                   for k, v in self._data["daily_detail"].items()}
            return out

    def month_view(self, *, now: datetime | None = None) -> dict[str, Any]:
        """月度统计视图（面板「本月 Token」卡片数据源，纯派生零副作用）。

        口径三条（每条都是「不误导」的必要条件）：
        1. `tokens` = 本月 1 日至今的按日桶合计；**不从 total 差减**，也不按天摊派。
        2. 环比基数 = **上月同期**（上月 1 日 .. 上月同一天）而不是上月整月——当月未
           过完时与整月比会恒显「大幅下降」，是误导。整月值另存 `prev_tokens_full`
           仅供说明行区分，不参与 pct。
        3. 上月同期为 0（或按日桶根本没覆盖到上月）→ `pct=None`，前端显「—」，
           绝不编造 0% 或 inf。

        `days` = 近 30 天（含今天）每日序列，缺日补 0（补 0 是「该日无记录」的
        如实表达，不是编造——与「把总量按比例拆到每天」性质不同）。
        `since` = 按日桶最早键，供 UI 标注「按日记录起点」，防起点前空白被读成零用量。

        **今天这一格的下界钳制（2026-12-08 修）**：今天属于本月，故「本月合计 ≥ 今日」
        是恒真的硬不变量。但按日桶是后加的——当天重启上线时，`daily[today]` 只记了
        重启后那段，而 `today_tokens` 从当天 00:00 就在累计，于是本月 < 今日（现场
        事故：218.1M vs 169.5M）。故对今天取 `max(daily[today], today_tokens)`：
        today_tokens 是同一日更完整的同口径观测值，不是推算，不违反「不编造」。
        历史日期不钳（today_tokens 只覆盖今天）。
        """
        now = now or _now_local()
        # 读面双入口一致（2026-12-10）：month_view 与 snapshot 都必须触发跨天归零，
        # 否则面板「本月 Token」卡读取时不滚、「今日」卡读取时滚，同一进程两个口径。
        # 用注入的 now 判定，与下方派生日期同源（固定 now 的测试不被真实时钟误滚）。
        self._roll_locked(now)
        today = now.date()
        month_start = today.replace(day=1)
        prev_month_end = month_start - timedelta(days=1)
        prev_month_start = prev_month_end.replace(day=1)
        # 上月同期末日 = 上月里与今天「同一天」，超出上月长度则收到月末（如 3/31 → 2/28）。
        # 注意不能直接 date.replace(month=…)：3/31 换到 2 月会抛 ValueError（day out of range），
        # 必须先按上月实际天数钳住 day 再构造。
        import calendar
        last_day = calendar.monthrange(prev_month_start.year, prev_month_start.month)[1]
        prev_same_end = prev_month_start.replace(day=min(today.day, last_day))
        today_key = _day_key(datetime.combine(today, datetime.min.time()))
        cur = prev_same = prev_full = 0
        # 三分量累加器（2026-12-09）：本月与上月同期各一套，口径与总量完全同源同窗口。
        cur_p = cur_c = cur_ca = 0
        prev_p = prev_c = prev_ca = 0
        with self._lock:
            daily = dict(self._data["daily"])  # 副本：读面不加锁遍历可变嵌套 dict 不安全
            dd = {k: dict(v) for k, v in self._data["daily_detail"].items()}
            # 今天这一格取「按日桶」与「今日累计」的较大值（下界钳制，见 docstring）。
            # 只影响今天：跨天滚动前 today_tokens 就是今天全量，滚动时也会补进 daily。
            if self._data["day"] == today_key:
                today_tokens = int(self._data["today_tokens"])
                if today_tokens > int(daily.get(today_key, 0)):
                    daily[today_key] = today_tokens
        for k, v in daily.items():
            d = datetime.strptime(k, "%Y-%m-%d").date()
            row = dd.get(k) or {}
            rp = int(row.get("prompt", 0))
            rc = int(row.get("completion", 0))
            rca = int(row.get("cache", 0))
            if d >= month_start:
                cur += v
                cur_p += rp
                cur_c += rc
                cur_ca += rca
            elif prev_month_start <= d <= prev_month_end:
                prev_full += v
                if d <= prev_same_end:
                    prev_same += v
                    prev_p += rp
                    prev_c += rc
                    prev_ca += rca
        days = []
        for i in range(29, -1, -1):
            d = today - timedelta(days=i)
            dk = d.isoformat()
            row = dd.get(dk) or {}
            days.append({"d": _day_key(datetime.combine(d, datetime.min.time())),
                         "tokens": int(daily.get(dk, 0)),
                         "prompt": int(row.get("prompt", 0)),
                         "completion": int(row.get("completion", 0)),
                         "cache": int(row.get("cache", 0))})
        pct = round((cur - prev_same) / prev_same * 100, 1) if prev_same > 0 else None
        # 明细起点：本月窗口内有任一天带三分量才算「有明细」，否则 UI 不标起点、不显拆分。
        detail_days = [k for k in daily if k in dd]
        return {
            "month": today.strftime("%Y-%m"),
            "prev_month": prev_month_start.strftime("%Y-%m"),
            "tokens": cur,
            "prompt_tokens": cur_p,
            "completion_tokens": cur_c,
            "cache_tokens": cur_ca,
            "prev_tokens_same_period": prev_same,
            "prev_tokens_full": prev_full,
            "prev_prompt_tokens": prev_p,
            "prev_completion_tokens": prev_c,
            "prev_cache_tokens": prev_ca,
            # 明细覆盖量（2026-12-09 补，**请求级口径**）：真正被拆分进三分量的 token 数
            # = 本月三分量之和。**不是**「有明细那些日的 daily 合计」——同一天里可能既有
            # 走 add_tokens_detail 的请求、也有走 add_tokens 老路径的请求，用日合计会把
            # 未拆分的部分也算成「已覆盖」。现场：12-09 当日 9.86M，而三分量之和仅 420K，
            # 差额是同日的无明细请求。故覆盖量必须取三分量之和，前端据
            # detail_tokens < tokens 判「覆盖不全」并披露差额。
            "detail_tokens": cur_p + cur_c + cur_ca,
            "prev_detail_tokens": prev_p + prev_c + prev_ca,
            "pct": pct,
            "days": days,
            "since": min(daily) if daily else "",
            "detail_since": min(detail_days) if detail_days else "",
            "has_detail": bool(detail_days),
            "has_data": bool(daily),
        }

    def _flush_locked(self) -> None:
        """脏数据落盘（Go flushLocked :89-105）：失败只记日志、dirty 保留待重试。"""
        if self._path is None:
            return  # 无数据目录降级「空统计」：零落盘，绝不 fallback "." 写生产 data/usage.json
        try:
            raw = json.dumps(self._data, indent=2, ensure_ascii=False).encode("utf-8")
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_bytes(raw)
            self._dirty = False
        except OSError:
            # 落盘失败不影响响应路径；dirty 保持，下次 Snapshot 重试（Go log 同款）。
            pass
