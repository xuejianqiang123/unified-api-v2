"""月度统计 token 卡片判据（2026-12-08 新增）。

需求：概览页在既有三张用量卡（今日请求 / 今日 Token / 累计 Token）之外，新增
「本月 Token」卡片——展示当月合计、与上月同期对比、近 30 日每日用量走势，并
具备数值格式化、加载态、空数据态与响应式布局。

数据源纪律（不编造）：
1. 账本 `data/usage.json` 原本只有 today/total 单调累计，**没有按日历史**；
   `activity.jsonl` 的 tokens 对 trae/relay/codearts/loomy 恒为 -1（Go 保真项），
   无法派生按日 token。故本卡片的唯一诚实来源是账本新增的**按日桶 daily**——
   由账本自己逐日累加、重启不清零，不从日志反推、不按总量按比例摊派。
2. daily 是新字段：旧账本无此键必须照读（从空起），并如实标注「按日记录起点」，
   不把「起点之前」谎称为「0 用量」。
3. 环比必须与**上月同期**（上月 1 日至上月同一天）比，不是与上月整月比——
   当月未过完时与整月对比会恒显「下降」，属误导。
4. 快照必须深拷贝 daily，否则调用方改返回值会污染进程内账本。

判据分两层：账本/派生视图（可跑真值）+ 面板壳静态断言（文案与结构锚点）。
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from python_migration.unified_api.inflight import InFlightCounter  # noqa: E402
from python_migration.unified_api.panel.runtime_api import build_runtime_router  # noqa: E402
from python_migration.unified_api.usage_stats import UsageStats  # noqa: E402

_INDEX = Path(__file__).resolve().parents[1] / "panel" / "index.html"

_CST = timezone(timedelta(hours=8))


def _html() -> str:
    return _INDEX.read_text(encoding="utf-8")


def _today_key() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def _book_with_daily(tmp_path: Path, daily: dict[str, int]) -> UsageStats:
    """预写带按日桶的账本档，再构造（模拟「账本已跑过若干天」）。"""
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "day": "", "today_req": 0, "today_tokens": 0,
        "total_req": 0, "total_tokens": 0, "since": "2026-11-01T00:00:00+08:00",
        "daily": daily,
    }, ensure_ascii=False), encoding="utf-8")
    return UsageStats(p)


# ---------------------------------------------------------------- 1. 按日桶累加

def test_daily_bucket_accumulates_same_day():
    u = UsageStats(None)
    u.add_tokens_detail(total=100, prompt=60, completion=40, cache=0)
    u.add_tokens_detail(total=50, prompt=30, completion=20, cache=0)
    snap = u.snapshot()
    assert snap["daily"][_today_key()] == 150, "同一日多次累加必须落在同一个日期桶"


# ---------------------------------------------------------------- 1b. 月度三分量（输入/输出/缓存）

def _book_with_daily_detail(tmp_path: Path, daily_detail: dict) -> UsageStats:
    """预写带「按日三分量」的账本档。daily_detail = {date: {prompt,completion,cache}}。

    注意同时按三分量之和填好 `daily`：`month_view` 以 `daily` 为主循环（这是正确设计——
    daily 是总量真值源，三分量只是它的拆分视图），三分量若不在 daily 里就是孤儿键、
    会被构造期过滤掉。故 fixture 必须两者自洽，否则测的不是实现而是 fixture 的错。
    """
    daily = {k: v["prompt"] + v["completion"] + v["cache"] for k, v in daily_detail.items()}
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "day": "", "today_req": 0, "today_tokens": 0,
        "total_req": 0, "total_tokens": 0, "since": "2026-11-01T00:00:00+08:00",
        "daily": daily, "daily_detail": daily_detail,
    }, ensure_ascii=False), encoding="utf-8")
    return UsageStats(p)


def test_daily_detail_accumulates_three_components():
    """按日桶必须同时记「输入/输出/缓存」三分量，不能只记总数。

    需求（用户 2026-12-09）：月度统计要按输入、输出、缓存拆分，不能只有一个总数。
    与既有的 today_/total_ 六键同口径：prompt=新增输入（已扣缓存）、completion=输出、
    cache=缓存命中，三项之和 == total。
    """
    u = UsageStats(None)
    u.add_tokens_detail(total=100, prompt=60, completion=40, cache=0)
    u.add_tokens_detail(total=50, prompt=20, completion=10, cache=20)
    snap = u.snapshot()
    d = snap["daily_detail"][_today_key()]
    assert d["prompt"] == 80, "输入未按日累加"
    assert d["completion"] == 50, "输出未按日累加"
    assert d["cache"] == 20, "缓存未按日累加"
    assert d["prompt"] + d["completion"] + d["cache"] == 150, "三分量之和必须等于按日 total"


def test_daily_detail_only_counts_detail_path():
    """`add_tokens`（无明细路径）只累加 total，不得凭空造出三分量（不编造）。

    与既有 today_prompt_tokens 同款：无明细观测时这些位保持 0，UI 靠 detail_since 标注起点。
    """
    u = UsageStats(None)
    u.add_tokens(500)  # 只有总量，无三分量
    snap = u.snapshot()
    d = snap["daily_detail"].get(_today_key())
    assert d is None or (d["prompt"] == 0 and d["completion"] == 0 and d["cache"] == 0), \
        "无明细观测时不得编造三分量"


def test_month_view_exposes_three_components(tmp_path):
    """月度视图必须下发本月三分量合计 + 环比基数 + 明细起点，供卡片展示。"""
    u = _book_with_daily_detail(tmp_path, {
        "2026-11-05": {"prompt": 10, "completion": 5, "cache": 5},   # 上月同期
        "2026-11-20": {"prompt": 99, "completion": 0, "cache": 0},   # 上月同期外
        "2026-12-01": {"prompt": 100, "completion": 40, "cache": 60},
        "2026-12-08": {"prompt": 200, "completion": 80, "cache": 120},
    })
    mv = u.month_view(now=datetime(2026, 12, 8, 20, 0, tzinfo=_CST))
    assert mv["prompt_tokens"] == 300, "本月输入合计错"
    assert mv["completion_tokens"] == 120, "本月输出合计错"
    assert mv["cache_tokens"] == 180, "本月缓存合计错"
    assert mv["prompt_tokens"] + mv["completion_tokens"] + mv["cache_tokens"] == mv["tokens"], \
        "本月三分量之和必须等于本月合计"
    # 环比基数同样要分三项（只算上月同期）
    assert mv["prev_prompt_tokens"] == 10 and mv["prev_completion_tokens"] == 5
    assert mv["prev_cache_tokens"] == 5


def test_month_view_detail_components_zero_when_no_detail(tmp_path):
    """按日桶无三分量（旧档/无明细路径）→ 三分量显 0 且 detail_since 为空，不编造。"""
    u = _book_with_daily(tmp_path, {"2026-12-08": 500})
    mv = u.month_view(now=datetime(2026, 12, 8, 20, 0, tzinfo=_CST))
    assert mv["tokens"] == 500
    assert mv["prompt_tokens"] == 0 and mv["completion_tokens"] == 0 and mv["cache_tokens"] == 0
    assert mv["detail_since"] == "", "无明细时不得伪造明细起点"


def test_daily_detail_cleaned_and_pruned_with_daily(tmp_path):
    """按日三分量必须与 daily 同生命周期：坏值清洗、孤儿键（不在 daily 里）剔除。"""
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "day": "", "today_req": 0, "today_tokens": 0,
        "total_req": 0, "total_tokens": 0, "since": "2026-11-01T00:00:00+08:00",
        # daily 里只有 12-01 与 12-02（12-02 的 daily 值刻意与三分量不一致，测清洗独立性）
        "daily": {"2026-12-01": 10, "2026-12-02": 7},
        "daily_detail": {
            "2026-12-01": {"prompt": 6, "completion": 2, "cache": 2},
            "bad-key": {"prompt": 1, "completion": 1, "cache": 1},      # 键非法 → 丢弃
            "2026-12-02": {"prompt": -1, "completion": 4, "cache": 3},  # 单分量负值 → 归零
            "2026-12-03": {"prompt": 1, "completion": 1, "cache": 1},   # 不在 daily 里 → 孤儿，剔除
        },
    }, ensure_ascii=False), encoding="utf-8")
    u = UsageStats(p)
    snap = u.snapshot()
    dd = snap["daily_detail"]
    assert "bad-key" not in dd, "非法日期键未清洗"
    assert "2026-12-03" not in dd, "孤儿三分量（daily 无此日）未剔除"
    assert dd["2026-12-02"]["prompt"] == 0, "单分量负值未归零"
    assert dd["2026-12-02"]["completion"] == 4 and dd["2026-12-02"]["cache"] == 3, \
        "一个分量坏值不得牵连另外两个（逐项清洗）"


def test_daily_detail_is_deep_copied():
    """按日三分量是嵌套可变 dict，快照必须深拷贝。"""
    u = UsageStats(None)
    u.add_tokens_detail(total=10, prompt=5, completion=3, cache=2)
    snap = u.snapshot()
    snap["daily_detail"][_today_key()]["prompt"] = 9999
    assert u.snapshot()["daily_detail"][_today_key()]["prompt"] == 5, "快照未深拷贝，污染了账本"


def test_daily_detail_survives_restart(tmp_path):
    p = tmp_path / "data" / "usage.json"
    u = UsageStats(p)
    u.add_tokens_detail(total=100, prompt=60, completion=40, cache=0)
    u.snapshot()
    v = UsageStats(p)
    d = v.snapshot()["daily_detail"][_today_key()]
    assert d["prompt"] == 60 and d["completion"] == 40, "按日三分量必须持久化"


def test_daily_bucket_ignores_nonpositive():
    u = UsageStats(None)
    u.add_tokens(0)
    u.add_tokens(-1)  # 观测缺失哨兵，真值只可能 ≥0
    assert u.snapshot()["daily"] == {}, "非正 token 不得写入按日桶（不编造）"


def test_daily_bucket_survives_restart(tmp_path):
    p = tmp_path / "data" / "usage.json"
    u = UsageStats(p)
    u.add_tokens(42)
    u.snapshot()  # 读时才落盘
    v = UsageStats(p)
    assert v.snapshot()["daily"][_today_key()] == 42, "按日桶必须持久化，重启不清零"


# ---------------------------------------------------------------- 2. 旧档兼容与坏值清洗

def test_legacy_file_without_daily_reads_as_empty(tmp_path):
    """旧账本（无 daily 键）必须从空起、不抛异常，既有字段照读。

    注意 `day` 刻意用**确定过期的日期**：本判据原本写死 `"2026-12-08"`，而那天
    恰好就是运行当天，2026-12-08 引入「读档自愈」（把今天的按日桶对齐到
    today_tokens）后，`day == 今天` 的旧档会被合法地补出今天桶，于是
    `daily == {}` 断言变红。改用过期日期后，本判据只测它本来要测的东西
    （旧档兼容 + 不抛异常），不再受运行日期影响；
    「day == 今天时会被自愈补桶」由 `test_ledger_self_heals_today_bucket_on_load`
    单独覆盖。
    """
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"day": "2020-01-01", "today_req": 1, "today_tokens": 9,
                             "total_req": 1, "total_tokens": 9}), encoding="utf-8")
    u = UsageStats(p)
    snap = u.snapshot()
    # 2026-12-10 契约更新：读面 snapshot 也触发跨天滚动，旧 today_tokens 补进**昨日桶**
    # （_roll_locked 既有补账语义，防「今日 218M > 本月 169M」旧事故），不是写进今天。
    # 本判据原意（旧档兼容 + 既有字段照读）不变，只把「daily 恒空」改为精确的昨日桶断言。
    assert snap["daily"] == {"2020-01-01": 9}, \
        "旧账本无 daily 键须由跨天补账落昨日桶，既不得抛异常也不得写进今天"
    assert snap["total_tokens"] == 9, "既有字段照读，不因新字段丢失"


def test_daily_bad_entries_are_dropped(tmp_path):
    daily = {
        "2026-12-01": 10,
        "2026-12-02": -5,          # 负值：丢弃
        "2026-12-03": "many",      # 非 int：丢弃
        "2026-12-04": True,        # bool 冒充 int：丢弃
        "bad-key": 7,              # 键格式非法：丢弃
        "2026-13-40": 8,           # 非法日期：丢弃
    }
    u = _book_with_daily(tmp_path, daily)
    assert u.snapshot()["daily"] == {"2026-12-01": 10}


def test_daily_keeps_only_recent_window(tmp_path):
    """保留窗口：跨月对比只需覆盖上月整月，超窗口的旧键必须裁掉，防账本无限膨胀。"""
    base = datetime(2026, 12, 8, tzinfo=_CST)
    daily = {(base - timedelta(days=i)).strftime("%Y-%m-%d"): 1 for i in range(95)}
    u = _book_with_daily(tmp_path, daily)
    u.add_tokens(1)  # 触发裁剪
    got = u.snapshot()["daily"]
    assert len(got) <= 90, f"按日桶未裁剪，当前 {len(got)} 键"
    assert _today_key() in got, "裁剪不得删掉今天"
    assert min(got) >= (base - timedelta(days=89)).strftime("%Y-%m-%d"), "裁剪必须删最旧的键"


def test_cross_day_roll_backfills_prev_day_bucket(tmp_path):
    """跨天滚动必须把前一天的 `today_tokens` 补进按日桶（2026-12-08 修）。

    为什么需要：按日桶是后加的，`today_tokens` 在旧代码时代就存在。若滚动时只是
    把 today 清零而不补账，任何「当天上线/重启后跨天」的用量都会**永久漏记**
    （现场事故的直接成因）。补账取 max，幂等且只增不减。
    """
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "day": "2020-01-01",          # 旧日
        "today_req": 5, "today_tokens": 777,
        "total_req": 5, "total_tokens": 777,
        "since": "2020-01-01T00:00:00+08:00",
        "daily": {},                  # 该日从未进过按日桶
    }, ensure_ascii=False), encoding="utf-8")
    u = UsageStats(p)
    u.add_tokens(3)                   # 触发跨天滚动（今天是 2026-12-08）
    got = u.snapshot()["daily"]
    assert got.get("2020-01-01") == 777, "跨天时必须把前一天的 today_tokens 补进按日桶"
    assert got.get(_today_key()) == 3, "今天只记新累加的 3"


def test_cross_day_roll_backfill_is_idempotent(tmp_path):
    """补账取 max，重复滚动/已有更大值时不倒扣。"""
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "day": "2020-01-01",
        "today_req": 5, "today_tokens": 100,
        "total_req": 5, "total_tokens": 100,
        "since": "2020-01-01T00:00:00+08:00",
        "daily": {"2020-01-01": 900},   # 按日桶已比 today_tokens 大
    }, ensure_ascii=False), encoding="utf-8")
    u = UsageStats(p)
    u.add_tokens(3)
    assert u.snapshot()["daily"]["2020-01-01"] == 900, "已有更大的按日值时不得被改小"


def test_ledger_self_heals_today_bucket_on_load(tmp_path):
    """读档时必须把今天的按日桶对齐到 `today_tokens`（自愈，只增不减）。

    现场（2026-12-08）：重启后 `usage.daily["2026-12-08"]=170.6M` 而
    `usage_month.tokens=219.2M`——同一份账本两个数，读面内部不自洽。
    根因是 `today_tokens` 与 `daily` 两套独立累加，进程在「today 已累计、daily
    未写」的窗口内重启后，`daily[today]` 永久偏小。`_roll_locked` 的跨天补账
    治不了「当天内重启」，故构造时补一次。
    """
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "day": _today_key(),                 # 今天
        "today_req": 1736, "today_tokens": 218056265,
        "total_req": 7613, "total_tokens": 1254516477,
        "since": "2026-11-22T17:38:33+08:00",
        "daily": {_today_key(): 169468010},  # 偏小的按日桶
    }, ensure_ascii=False), encoding="utf-8")
    u = UsageStats(p)
    snap = u.snapshot()
    assert snap["daily"][_today_key()] == 218056265, \
        "读档未自愈：daily[today] 仍小于 today_tokens，读面会自相矛盾"
    # 自愈必须落盘（否则每次重启都从头偏小）
    again = UsageStats(p).snapshot()
    assert again["daily"][_today_key()] == 218056265, "自愈结果未落盘"


def test_ledger_heal_never_shrinks_bucket(tmp_path):
    """自愈只增不减：按日桶已大于 today_tokens 时不得被改小。"""
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "day": _today_key(),
        "today_req": 1, "today_tokens": 100,
        "total_req": 1, "total_tokens": 100,
        "since": "2026-11-01T00:00:00+08:00",
        "daily": {_today_key(): 900},
    }, ensure_ascii=False), encoding="utf-8")
    u = UsageStats(p)
    assert u.snapshot()["daily"][_today_key()] == 900, "自愈把已有的更大值改小了"


def test_ledger_heal_skips_when_day_is_stale(tmp_path):
    """账本 day 不是今天时不得自愈（今日位已过期，交给跨天滚动处理）。"""
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "day": "2020-01-01",
        "today_req": 1, "today_tokens": 5000,
        "total_req": 1, "total_tokens": 5000,
        "since": "2020-01-01T00:00:00+08:00",
        "daily": {},
    }, ensure_ascii=False), encoding="utf-8")
    u = UsageStats(p)
    snap = u.snapshot()
    # 2026-12-10：读面 roll 把旧 today 补进昨日桶（今日位归零），不得写进今天。
    assert snap["daily"] == {"2020-01-01": 5000}, \
        "过期账本旧 today_tokens 须补进昨日桶，不得写进今天"
    assert snap["today_tokens"] == 0 and snap["day"] != "2020-01-01", \
        "过期今日位须归零"


# ---------------------------------------------------------------- 3. 快照隔离

def test_snapshot_daily_is_deep_copied():
    u = UsageStats(None)
    u.add_tokens(10)
    snap = u.snapshot()
    snap["daily"][_today_key()] = 9999  # 调用方改返回值
    assert u.snapshot()["daily"][_today_key()] == 10, "快照 daily 必须是副本，改它不得污染账本"


# ---------------------------------------------------------------- 4. 月度派生视图

def test_month_view_sums_current_month_only(tmp_path):
    u = _book_with_daily(tmp_path, {
        "2026-11-30": 500,   # 上月
        "2026-12-01": 100,   # 本月
        "2026-12-08": 250,   # 本月
    })
    mv = u.month_view(now=datetime(2026, 12, 8, 11, 0, tzinfo=_CST))
    assert mv["month"] == "2026-12" and mv["tokens"] == 350


def test_month_view_compares_prev_month_same_period(tmp_path):
    """环比必须与上月同期比：上月 1..8 日 40，本月 60 → +50.0%。"""
    u = _book_with_daily(tmp_path, {
        "2026-11-05": 40,    # 上月同期（1..8 日）内
        "2026-11-20": 900,   # 上月同期之外——不得计入环比基数
        "2026-12-03": 60,
    })
    mv = u.month_view(now=datetime(2026, 12, 8, 11, 0, tzinfo=_CST))
    assert mv["prev_month"] == "2026-11"
    assert mv["prev_tokens_same_period"] == 40, "上月同期基数算错（混入了整月用量）"
    assert mv["prev_tokens_full"] == 940, "整月用量另存，供说明行区分"
    assert mv["pct"] == 50.0


def test_month_view_pct_none_when_prev_period_empty(tmp_path):
    u = _book_with_daily(tmp_path, {"2026-12-03": 60})
    mv = u.month_view(now=datetime(2026, 12, 8, 11, 0, tzinfo=_CST))
    assert mv["pct"] is None, "上月同期无数据时不得编造 0% 或无穷大百分比"


def test_month_view_handles_january_rollover(tmp_path):
    """跨年：1 月的上月是去年 12 月（同期=12/1..12/8，不是 12 月整月）。"""
    u = _book_with_daily(tmp_path, {"2025-12-05": 70, "2025-12-31": 500, "2026-01-02": 30})
    mv = u.month_view(now=datetime(2026, 1, 8, 11, 0, tzinfo=_CST))
    assert mv["month"] == "2026-01" and mv["prev_month"] == "2025-12"
    assert mv["tokens"] == 30
    assert mv["prev_tokens_same_period"] == 70, "12/31 不在「上月同期」窗口内"
    assert mv["prev_tokens_full"] == 570


def test_month_view_clamps_same_period_to_prev_month_end(tmp_path):
    """3/31 的上月同期末日不能溢出成 2/31——须收到 2 月末（2/28）。"""
    u = _book_with_daily(tmp_path, {"2026-02-27": 10, "2026-02-28": 20, "2026-03-31": 5})
    mv = u.month_view(now=datetime(2026, 3, 31, 11, 0, tzinfo=_CST))
    assert mv["prev_tokens_same_period"] == 30


def test_month_view_days_series_is_30_days_ending_today(tmp_path):
    u = _book_with_daily(tmp_path, {"2026-12-07": 5})
    mv = u.month_view(now=datetime(2026, 12, 8, 11, 0, tzinfo=_CST))
    days = mv["days"]
    assert len(days) == 30, "走势序列必须是近 30 天"
    assert days[-1]["d"] == "2026-12-08", "末项必须是今天"
    assert days[0]["d"] == "2026-11-09", "首项必须是 29 天前"
    assert days[-2]["tokens"] == 5
    assert all(isinstance(d["tokens"], int) for d in days), "缺日补 0，不留 None"


def test_month_view_marks_daily_since(tmp_path):
    u = _book_with_daily(tmp_path, {"2026-12-05": 1, "2026-12-06": 2})
    mv = u.month_view(now=datetime(2026, 12, 8, 11, 0, tzinfo=_CST))
    assert mv["since"] == "2026-12-05", "必须给出按日记录起点，供 UI 如实标注"


def test_month_view_empty_ledger_is_honest(tmp_path):
    u = UsageStats(tmp_path / "data" / "usage.json")
    mv = u.month_view(now=datetime(2026, 12, 8, 11, 0, tzinfo=_CST))
    assert mv["tokens"] == 0 and mv["has_data"] is False and mv["since"] == ""


# ---------------------------------------------------------------- 4b. 本月 ≥ 今日（硬不变量）

def test_month_tokens_never_less_than_today_tokens(tmp_path):
    """**本月合计必须 ≥ 今日用量**——今天属于本月，这是恒真的硬不变量。

    现场事故（2026-12-08，真实 8900）：面板显示「今日 Token 218.1M / 本月 Token 169.5M」，
    今日竟比本月多 48.6M。根因：按日桶 `daily` 是当天**重启上线**后才开始记账的，
    而 `today_tokens` 从当天 00:00 就在累计（旧代码无 daily 桶）——两者差额正是
    「今日重启前那段用量」，它从未写进任何按日桶。本月合计只读 daily，于是本月 < 今日。

    修法：`month_view` 对本月的「今天」这一格做**下界钳制**——当日按日桶值若小于
    `today_tokens`，按 `today_tokens` 计（today_tokens 是同一日更完整、同口径的观测值，
    不是推算，故不违反「不编造」）。历史日期无此问题（today_tokens 只覆盖今天）。
    """
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "day": "2026-12-08",
        "today_req": 1736, "today_tokens": 218056265,   # 今日全量（含重启前）
        "total_req": 7613, "total_tokens": 1254516477,
        "since": "2026-11-22T17:38:33+08:00",
        # 按日桶只有重启后那段：169.5M < 今日 218.1M
        "daily": {"2026-12-08": 169468010},
    }, ensure_ascii=False), encoding="utf-8")
    u = UsageStats(p)
    mv = u.month_view(now=datetime(2026, 12, 8, 20, 0, tzinfo=_CST))
    assert mv["tokens"] >= 218056265, (
        "本月合计 %d 小于今日 %d——今天属于本月，本月不可能少于今日" %
        (mv["tokens"], 218056265))
    # 走势序列的今天那一格也必须同步钳制，否则卡片主数值与柱状图自相矛盾
    assert mv["days"][-1]["d"] == "2026-12-08"
    assert mv["days"][-1]["tokens"] >= 218056265, "走势序列末项（今天）未同步钳制"


def test_month_tokens_today_clamp_only_applies_to_today(tmp_path):
    """钳制只作用于「今天」这一格：历史日期的按日桶值原样输出，不被 today_tokens 影响。"""
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "day": "2026-12-08",
        "today_req": 1, "today_tokens": 500,
        "total_req": 1, "total_tokens": 500,
        "since": "2026-11-01T00:00:00+08:00",
        "daily": {"2026-12-07": 90, "2026-12-08": 10},  # 今天桶只有 10，被钳到 500
    }, ensure_ascii=False), encoding="utf-8")
    u = UsageStats(p)
    mv = u.month_view(now=datetime(2026, 12, 8, 20, 0, tzinfo=_CST))
    assert mv["tokens"] == 590, "应为 12-07 的 90 + 今天钳制后的 500"
    assert mv["days"][-2]["tokens"] == 90, "历史日期不得被 today_tokens 覆盖"
    assert mv["days"][-1]["tokens"] == 500


def test_month_tokens_uses_daily_when_it_exceeds_today(tmp_path):
    """today_tokens 小于按日桶时（跨天滚动后又回填等情形）取较大值，绝不倒扣。"""
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "day": "2026-12-08",
        "today_req": 1, "today_tokens": 100,
        "total_req": 1, "total_tokens": 100,
        "since": "2026-11-01T00:00:00+08:00",
        "daily": {"2026-12-08": 400},
    }, ensure_ascii=False), encoding="utf-8")
    u = UsageStats(p)
    mv = u.month_view(now=datetime(2026, 12, 8, 20, 0, tzinfo=_CST))
    assert mv["tokens"] == 400, "取 max(daily, today_tokens)，不得把已有的按日值改小"


def test_month_tokens_prev_period_unaffected_by_today_clamp(tmp_path):
    """上月同期环比基数不得被今天的钳制污染（钳制只碰本月今天那一格）。"""
    p = tmp_path / "data" / "usage.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "day": "2026-12-08",
        "today_req": 1, "today_tokens": 1000,
        "total_req": 1, "total_tokens": 1000,
        "since": "2026-11-01T00:00:00+08:00",
        "daily": {"2026-11-05": 200, "2026-12-08": 10},
    }, ensure_ascii=False), encoding="utf-8")
    u = UsageStats(p)
    mv = u.month_view(now=datetime(2026, 12, 8, 20, 0, tzinfo=_CST))
    assert mv["prev_tokens_same_period"] == 200, "上月同期必须原样，不受今天钳制影响"
    assert mv["pct"] == 400.0, "本月 1000 / 上月同期 200 → +400.0%"


# ---------------------------------------------------------------- 5. 端点接线

def _client(tmp_path: Path, usage):
    st = SimpleNamespace(base=str(tmp_path), audit=None)
    app = FastAPI()
    app.include_router(build_runtime_router(st, counter=InFlightCounter(),
                                            aliases={}, pool_cfg={}, usage=usage))
    return TestClient(app)


def test_runtime_exposes_usage_month(tmp_path):
    book = UsageStats(tmp_path / "data" / "usage.json")
    book.add_tokens(123)
    c = _client(tmp_path, book)
    d = c.get("/api/panel/runtime").json()["data"]
    assert "usage_month" in d, "/runtime 未下发月度视图，前端无从取数"
    assert d["usage_month"]["tokens"] == 123
    assert d["usage"]["today_tokens"] == 123, "既有 usage 键不得被改动"


def test_runtime_without_ledger_omits_usage_month(tmp_path):
    c = _client(tmp_path, None)
    d = c.get("/api/panel/runtime").json()["data"]
    assert "usage_month" not in d, "账本未接线时不得造零值假账本"


# ---------------------------------------------------------------- 6. 面板壳锚点

def test_month_card_present_in_overview_cards():
    html = _html()
    assert "card-month" in html, "缺少月度卡片容器类名"
    assert "usage_month" in html, "卡片未消费 /runtime 的 usage_month"
    assert "本月 Token" in html
    assert "mb-bars" in html, "缺少每日用量走势容器"


def test_month_card_compares_prev_same_period():
    html = _html()
    assert "较上月同期" in html, "环比文案必须点明「同期」口径，避免与整月比产生误读"
    assert "prev_tokens_same_period" in html


def test_month_card_has_empty_and_loading_states():
    html = _html()
    assert "skel" in html, "缺少加载骨架样式"
    assert "暂无按日数据" in html or "用量账本未接线" in html, "缺少空数据态文案"


def test_month_card_spans_full_row_and_is_responsive():
    html = _html()
    start = html.find(".card-month{")
    assert start >= 0, "缺少 .card-month 规则"
    block = html[start:html.find("}", start) + 1]
    assert "grid-column" in block, "月度卡片未跨整行，会挤坏三卡并排布局"
    assert "@media" in html, "缺少响应式断点"


def test_month_card_marks_daily_since():
    html = _html()
    assert "按日记录起点" in html or "起记录按日用量" in html, \
        "必须标注按日桶起点，否则起点之前的空白会被读成「零用量」"


def test_zero_bar_is_visible_against_card_background():
    """零值柱必须与卡片底色有可辨对比。

    现场（2026-12-08，真实 8900）：按日桶首日只有今天有数据，其余 29 天为 0。
    首版零值柱取 `var(--line)`(#1f2833)，与卡片底 #141a23 对比过低，1440 实测
    整片走势几乎不可见，被读成「图表没渲染」——而真实语义是「这些天确实无用量」。
    判据锁：零值柱不得使用 --line / --card 这类与底色同族的低对比变量。
    """
    html = _html()
    start = html.find(".mb-bar.zero{")
    assert start >= 0, "缺少 .mb-bar.zero 规则"
    block = html[start:html.find("}", start) + 1]
    for low_contrast in ("var(--line)", "var(--card)", "var(--bg)"):
        assert low_contrast not in block, \
            f"零值柱使用了 {low_contrast}，与卡片底色对比过低会不可见"
    assert "rgba(" in block, "零值柱应显式给半透明中性色，保证与卡片底可辨"


def test_month_card_no_emoji_in_card_area():
    html = _html()
    start = html.find("const monthCard=")
    assert start > 0, "未找到 monthCard 渲染函数"
    seg = html[start:start + 3600]
    assert not any(ord(ch) > 0x1F000 for ch in seg), "月度卡片区出现 emoji（团队 P0：禁 emoji）"


def test_month_card_renders_three_component_breakdown():
    """月度卡必须渲染「输入 / 输出 / 缓存」三段（用户 2026-12-09 明确要求）。

    **执行判据**，不是静态字符串检查：静态检查（`"输入" in html`）是假绿——
    把 `detailRow=mm.has_detail ? … : ''` 改成恒 false 后，字符串仍在源码里，
    断言照样通过（P010/P011/P014 同型）。故调 Node 真跑 `monthCard`，检查渲染结果。
    """
    r = _render_check()
    assert r is not None, "未找到 node 或渲染检查脚本，无法执行判据（不允许静默跳过）"
    assert r["ok"], "月度卡三分量渲染判据失败：\n" + json.dumps(r, ensure_ascii=False, indent=2)


def _render_check():
    """跑 `.design/panel-harness/month_card_render_check.js`，返回其 JSON 结果。

    node 不可用时返回 None（由调用方显式失败，绝不静默跳过——静默跳过等于假绿）。
    """
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        return None
    script = _ROOT / ".design" / "panel-harness" / "month_card_render_check.js"
    if not script.exists():
        return None
    p = subprocess.run([node, str(script), str(_INDEX)],
                       capture_output=True, text=True, timeout=60,
                       encoding="utf-8", errors="replace")
    try:
        return json.loads(p.stdout)
    except ValueError:
        return None


def test_month_card_hides_breakdown_when_no_detail():
    """无明细（has_detail=false）时不得把三分量画成三个 0——「没有拆分」≠「都是 0」。

    同样走执行判据（见 `test_month_card_renders_three_component_breakdown` 的说明）。
    """
    r = _render_check()
    assert r is not None, "未找到 node 或渲染检查脚本，无法执行判据"
    case = next((c for c in r["cases"] if "has_detail=false" in c["name"]), None)
    assert case is not None, "渲染检查脚本缺少「无明细」用例"
    assert case["pass"], "无明细时仍渲染三分量（会把「无拆分」读成「都是 0」）：" + case["detail"]


# ------------------------------------------- 7. 三分量覆盖度披露（2026-12-09 补）
#
# 现场（真实 8900，2026-12-09）：本月合计 296,555,671，而输入 2,157 / 输出 1,680 /
# 缓存 335,744，三段之和 339,581——只有合计的 0.11%。这不是算错：12-08 全天与 12-09
# 部分请求走的是不带明细的 `add_tokens` 老路径，`daily_detail` 只覆盖真正观测到分量的
# 那部分。但卡片把 296.6M 与 339.6K 并列却不说覆盖关系，读起来就是「拆分算错了」——
# 与上一轮「今日 218.1M > 本月 169.5M」是同一类**读面不自洽**事故。
#
# 故：账本必须额外下发 `detail_tokens`（有明细那些日的总量），前端据此显式披露
# 「三分量只覆盖多少、剩余多少无法拆分」。披露是硬要求，不是可选文案。


def test_month_view_reports_detail_coverage(tmp_path):
    """`detail_tokens` = **请求级**覆盖量，即本月三分量之和。

    口径必须取三分量之和，不能取「有明细那些日的 daily 合计」：同一天里可能既有走
    `add_tokens_detail` 的请求、也有走 `add_tokens` 老路径的请求。现场（真实 8900）：
    12-09 当日 daily=9.86M，而三分量之和仅 420K，差额全是同日无明细请求。若用日合计
    当覆盖量，会把未拆分的 9.4M 谎报成「已覆盖」——那正是本轮要消灭的不自洽。
    """
    u = _book_with_daily_detail(tmp_path, {
        "2026-12-01": {"prompt": 100, "completion": 40, "cache": 60},   # 有明细，合计 200
        "2026-12-08": {"prompt": 200, "completion": 80, "cache": 120},  # 有明细，合计 400
    })
    # 再手工补一天「只有总量、无明细」的记账（老路径 add_tokens 的效果）
    with u._lock:
        u._data["daily"]["2026-12-05"] = 5000
        u._dirty = True
    mv = u.month_view(now=datetime(2026, 12, 8, 20, 0, tzinfo=_CST))
    assert mv["tokens"] == 5600, "本月合计应含无明细那天"
    assert mv["detail_tokens"] == 600, "覆盖量 = 三分量之和（请求级），不含无明细部分"
    assert mv["detail_tokens"] < mv["tokens"], "本用例必须构造出「覆盖不全」才能验证披露逻辑"


def test_month_view_detail_coverage_counts_only_observed_components(tmp_path):
    """同一天内「有明细请求 + 无明细请求」混合时，覆盖量只算被观测到的那部分。

    这是与上一项的关键区别：把无明细请求的 token 也算进覆盖量，就是谎报。
    """
    u = _book_with_daily_detail(tmp_path, {
        "2026-12-09": {"prompt": 100, "completion": 40, "cache": 60},   # 被拆分的只有 200
    })
    # 同一天又有一批走老路径的请求（只加 daily，不加 daily_detail）
    with u._lock:
        u._data["daily"]["2026-12-09"] += 9800
        u._dirty = True
    mv = u.month_view(now=datetime(2026, 12, 9, 20, 0, tzinfo=_CST))
    assert mv["tokens"] == 10000
    assert mv["detail_tokens"] == 200, "覆盖量必须只算三分量之和，不得含同日无明细的 9800"
    assert mv["tokens"] - mv["detail_tokens"] == 9800


def test_month_view_detail_coverage_equals_total_when_full(tmp_path):
    """全部日子都有明细时 `detail_tokens == tokens`（覆盖度 100%，前端无需告警）。"""
    u = _book_with_daily_detail(tmp_path, {
        "2026-12-01": {"prompt": 100, "completion": 40, "cache": 60},
        "2026-12-08": {"prompt": 200, "completion": 80, "cache": 120},
    })
    mv = u.month_view(now=datetime(2026, 12, 8, 20, 0, tzinfo=_CST))
    assert mv["detail_tokens"] == mv["tokens"] == 600


def test_month_view_detail_coverage_zero_without_detail(tmp_path):
    """完全无明细时 `detail_tokens` 必须是 0（不是 tokens）——否则前端会误报「已覆盖」。"""
    u = _book_with_daily(tmp_path, {"2026-12-08": 500})
    mv = u.month_view(now=datetime(2026, 12, 8, 20, 0, tzinfo=_CST))
    assert mv["detail_tokens"] == 0
    assert mv["has_detail"] is False


def test_month_card_discloses_partial_coverage():
    """**执行判据**：明细覆盖不全时，卡片必须显式披露覆盖量与未覆盖量。

    覆盖不全却只并列展示「合计 296.6M / 输入 2.1K」= 读面不自洽，用户会判成算错
    （现场已发生一次同型事故）。披露文案必须同时给出：覆盖量、占比、未覆盖量。
    """
    r = _render_check()
    assert r is not None, "未找到 node 或渲染检查脚本，无法执行判据"
    case = next((c for c in r["cases"] if "覆盖不全" in c["name"]), None)
    assert case is not None, "渲染检查脚本缺少「覆盖不全」用例"
    assert case["pass"], "覆盖不全时未披露覆盖关系：\n" + case["detail"]


def test_month_card_no_coverage_warning_when_full():
    """**执行判据**：覆盖 100% 时不得画蛇添足地告警「只覆盖一部分」。"""
    r = _render_check()
    assert r is not None, "未找到 node 或渲染检查脚本，无法执行判据"
    case = next((c for c in r["cases"] if "覆盖完整" in c["name"]), None)
    assert case is not None, "渲染检查脚本缺少「覆盖完整」用例"
    assert case["pass"], "覆盖完整时误报未覆盖：" + case["detail"]


# ------------------------------------------- 8. 构建戳窄屏不得撑破视口
#
# 现场（2026-12-09，375 宽）：本轮把 PANEL_BUILD_STAMP 从「概览新增月度 Token 卡」
# 改成「月度 Token 卡按输入/输出/缓存三分量拆分（含覆盖度披露）」，文案变长后顶栏
# `.pill.prio` 在窄屏被硬切（无省略号，看起来像渲染坏了）。这是本轮改动引入的回归，
# 与本卡功能无关但同属「读面不自洽」，故锁住：构建戳必须有收缩与截断手段。


def test_build_stamp_can_shrink_on_narrow_screen():
    """构建戳必须能收缩（max-width）+ 截断（ellipsis），否则长文案撑破窄屏顶栏。"""
    html = _html()
    start = html.find(".pill.prio{")
    assert start >= 0, "缺少 .pill.prio 规则"
    block = html[start:html.find("}", start) + 1]
    assert "max-width" in block, \
        "构建戳未设 max-width：长文案在窄屏会把顶栏撑破（375 宽实测已复现）"
    assert "text-overflow" in block and "ellipsis" in block, \
        "构建戳被截断时必须显省略号，否则看起来像渲染坏了"
    assert "overflow" in block, "仅有 max-width 而无 overflow 不会真的截断"


def test_build_stamp_kept_short_enough():
    """构建戳文案不宜过长——它是判断「是否加载最新页面」的标记，不是功能说明。

    超过 60 字即在窄屏几乎必然需要截断，读者反而看不到版本日期。约束在此，
    避免下次又往里堆功能描述。
    """
    from python_migration.unified_api.panel.router import PANEL_BUILD_STAMP
    assert len(PANEL_BUILD_STAMP) <= 60, \
        f"构建戳 {len(PANEL_BUILD_STAMP)} 字过长（上限 60）：{PANEL_BUILD_STAMP}"
    # 日期必须在，否则失去「判断是否最新页面」的作用
    assert "2026-" in PANEL_BUILD_STAMP, "构建戳必须带日期"


# ------------------------------------------- 9. 每日柱 hover 提示的四项（2026-12-09 用户指出）
#
# 用户原话：「这边的提示应该也是输入、输出、缓存、总数」（截图红箭头指向单日柱的 tooltip）。
# 现状 title 只有「日期 · 总数 tokens」——月度卡主体已按三分量拆分，单日柱只给总数，
# 是同一份数据在两种粒度上的不一致。
#
# 但按日三分量同样是「有明细才有」：某日若只走 add_tokens 老路径，三项为 0。
# 此时**不能**印「输入 0 输出 0 缓存 0」——那是编造（同卡片主体「没有拆分≠都是 0」原则），
# 必须显式标注「无明细」。


def test_day_bar_tooltip_has_four_items():
    """**执行判据**：单日柱 hover 提示必须含日期 + 总数 + 输入 + 输出 + 缓存。"""
    r = _render_check()
    assert r is not None, "未找到 node 或渲染检查脚本，无法执行判据"
    case = next((c for c in r["cases"] if "hover 提示含输入" in c["name"]), None)
    assert case is not None, "渲染检查脚本缺少「每日柱 hover 四项」用例"
    assert case["pass"], "单日柱 hover 未给全四项：\n" + case["detail"]


def test_day_bar_tooltip_no_fake_zero_for_no_detail_day():
    """**执行判据**：无明细的日期，hover 不得印「输入 0 输出 0 缓存 0」，须标注无明细。"""
    r = _render_check()
    assert r is not None, "未找到 node 或渲染检查脚本，无法执行判据"
    case = next((c for c in r["cases"] if "无明细日期的 hover" in c["name"]), None)
    assert case is not None, "渲染检查脚本缺少「无明细日期 hover」用例"
    assert case["pass"], "无明细日期印了假三分量：\n" + case["detail"]


# ------------------------------------------- 10. 明细起点标注与「今日」解耦（2026-12-10）
def test_today_card_detail_since_is_explicitly_scoped():
    """「今日 Token」副行的起点标注必须写明「明细自 X 起」，不得裸写「X 起统计」。

    现场事故：截图「今日 Token 69.6M」副行标「12-05 起统计」，读者误以为今日从 12-05
    起算；实际那是明细（输入/输出/缓存）覆盖起点，与「今日」主数值无关。加限定词解耦。
    """
    html = _html()
    start = html.find("const sub=(p,c,ca,totalForShare)")
    assert start >= 0, "未找到 sub() 明细副行构造函数"
    seg = html[start:start + 900]
    assert "明细自" in seg and "起" in seg, \
        "明细起点标注缺少「明细自 X 起」限定词，仍与「今日」口径混淆"
    assert "' 起统计'" not in seg, \
        "裸「X 起统计」文案未移除：会被读成今日统计起点"
