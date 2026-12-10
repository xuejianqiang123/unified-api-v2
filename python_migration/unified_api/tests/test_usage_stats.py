"""L5 环1 用量账本测试（Go usagestats.go 平移）：UsageStats 单调累计 + 落盘恢复。

畏惧缺陷（变异定向）：
- add_tokens 的 <=0 哨兵漏过（污染 token 总量）→ 不计；
- 跨天把累计也清了（total 应单调）→ 只清 today；
- 落盘/恢复漂移（读时才写、脏标记）→ 往返一致；
- 坏档抛异常 → 从零起；
- **无数据目录降级（blocking 1）**：path=None 必须零磁盘 I/O、绝不 fallback "." 写生产
  data/usage.json（机械断言：碰盘即失败）。
- 四本账边界：本账本只写自己的 usage.json，不代写 usage.jsonl/checkin.json/ledger_file。
"""
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api.usage_stats import UsageStats  # noqa: E402


def test_add_req_and_tokens_accumulate():
    u = UsageStats(None)
    u.add_req()
    u.add_req()
    u.add_tokens(5)
    s = u.snapshot()
    assert s["today_req"] == 2 and s["total_req"] == 2
    assert s["today_tokens"] == 5 and s["total_tokens"] == 5


def test_add_tokens_nonpositive_skipped():
    u = UsageStats(None)
    u.add_tokens(0)
    u.add_tokens(-1)  # 观测缺失哨兵，真值只可能 ≥0
    s = u.snapshot()
    assert s["today_tokens"] == 0 and s["total_tokens"] == 0


def test_cross_day_roll_clears_today_keeps_total(tmp_path):
    p = tmp_path / "usage.json"
    p.write_text(json.dumps({"day": "2020-01-01", "today_req": 5, "today_tokens": 5,
                             "total_req": 10, "total_tokens": 10,
                             "since": "2020-01-01T00:00:00"}), encoding="utf-8")
    u = UsageStats(p)
    u.add_req()  # 触发跨天滚动：today 归零再 +1，total 继续累
    s = u.snapshot()
    assert s["today_req"] == 1 and s["today_tokens"] == 0   # 今日清零
    assert s["total_req"] == 11 and s["total_tokens"] == 10  # 累计单调不动


def test_snapshot_flushes_and_restores(tmp_path):
    p = tmp_path / "usage.json"
    u = UsageStats(p)
    u.add_req()
    u.add_tokens(7)
    u.snapshot()  # 读时才落盘
    assert p.exists()
    v = UsageStats(p)  # 重新构造从档恢复
    s = v.snapshot()
    assert s["total_req"] == 1 and s["total_tokens"] == 7


def test_bad_file_starts_from_zero(tmp_path):
    p = tmp_path / "usage.json"
    p.write_text("{not valid json", encoding="utf-8")
    u = UsageStats(p)  # 坏档从零起，不抛
    s = u.snapshot()
    assert s["total_req"] == 0 and s["total_tokens"] == 0


def test_none_mode_zero_disk_io(monkeypatch):
    # 机械断言：无数据目录（path=None）绝不碰盘——read_bytes/write_bytes 一旦被调即失败，
    # 堵死「fallback 成 '.' 写真实生产 data/usage.json」的回归（blocking 1）。
    def _boom(*a, **k):
        raise AssertionError("UsageStats(None) 不得触碰磁盘")
    monkeypatch.setattr(Path, "read_bytes", _boom)
    monkeypatch.setattr(Path, "write_bytes", _boom)
    u = UsageStats(None)
    u.add_req()
    u.add_tokens(3)
    s = u.snapshot()  # snapshot 触发 flush，但 None 模式必须零落盘
    assert s["total_req"] == 1 and s["total_tokens"] == 3


def test_none_mode_empty_start_documents_semantics():
    # 降级「空统计」= 空起、零落盘；进程内计数正常、重启归零（文档口径）。
    u = UsageStats(None)
    assert u.snapshot()["total_req"] == 0  # 构造起为空
    u.add_req()
    assert u.snapshot()["total_req"] == 1  # 内存计数仍工作（只是不落盘）


def test_unwritable_path_never_raises(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file", encoding="utf-8")  # 父路径是文件 → mkdir 失败
    u = UsageStats(blocker / "usage.json")
    u.add_req()
    s = u.snapshot()  # 落盘失败不上抛，数据照常返回
    assert s["total_req"] == 1


def test_four_ledger_boundary_only_own_file(tmp_path):
    # 只写自己的 usage.json；不代写 usage.jsonl / checkin.json / ledger_file（四本账不合并）。
    p = tmp_path / "usage.json"
    u = UsageStats(p)
    u.add_req()
    u.snapshot()
    names = sorted(x.name for x in tmp_path.iterdir())
    assert names == ["usage.json"]  # 仅此一本，别无旁写
    json.loads(p.read_text(encoding="utf-8"))  # 且是合法 JSON


# ---------------------------------------------------------------------------
# 跨天即归零（2026-12-10）：面板「今日」虚高事故的判据。
# 现状缺陷：_roll_locked() 只在写路径触发；若一整天只有 tokens=-1 的请求，
# add_tokens_detail 提前 return，磁盘账本 day 停在昨天，snapshot 照显昨日 today_*。
# 契约：读面（snapshot/month_view）也必须触发滚动——「今日」不能由写路径是否发生决定。
# ---------------------------------------------------------------------------
def _stale_day_ledger(tmp_path):
    """造一份昨日的账本档：today_* 非零、daily 已有昨日桶、total 单调。"""
    from datetime import datetime, timedelta
    yesterday = (datetime.now().astimezone() - timedelta(days=1)).strftime("%Y-%m-%d")
    p = tmp_path / "usage.json"
    p.write_text(json.dumps({
        "day": yesterday, "today_req": 5, "today_tokens": 100,
        "total_req": 900, "total_tokens": 99999,
        "since": "2026-11-22T00:00:00+08:00",
        "today_prompt_tokens": 10, "today_completion_tokens": 20,
        "today_cache_tokens": 70,
        "total_prompt_tokens": 1000, "total_completion_tokens": 2000,
        "total_cache_tokens": 3000,
        "detail_since": "2026-12-05T10:19:38+08:00",
        "daily": {yesterday: 100},
        "daily_detail": {yesterday: {"prompt": 10, "completion": 20, "cache": 70}},
    }, ensure_ascii=False), encoding="utf-8")
    return p, yesterday


def test_snapshot_rolls_stale_day_without_any_write_call(tmp_path):
    """V1：纯读 snapshot() 也必须把过期 today 归零并落盘——不依赖 add_req/add_tokens。"""
    p, yesterday = _stale_day_ledger(tmp_path)
    today = __import__("datetime").datetime.now().astimezone().strftime("%Y-%m-%d")
    u = UsageStats(p)
    s = u.snapshot()  # 全程没有任何写调用
    assert s["day"] == today, "snapshot 未滚动 day，仍显昨日"
    assert s["today_req"] == 0 and s["today_tokens"] == 0, \
        f"过期 today 未归零：req={s['today_req']} tokens={s['today_tokens']}"
    assert s["today_prompt_tokens"] == 0 and s["today_cache_tokens"] == 0, \
        "过期 today 明细未归零"
    assert s["total_req"] == 900 and s["total_tokens"] == 99999, \
        "滚动不得改动累计位"
    assert s["daily"].get(yesterday) == 100, \
        "昨日 today 必须补进 daily 桶（max 语义），不得丢失"
    # 落盘生效：磁盘上的档也已滚动（否则重启又回昨日）
    disk = json.loads(p.read_text(encoding="utf-8"))
    assert disk["day"] == today and disk["today_tokens"] == 0, \
        "滚动未落盘，重启后今日又将显昨日值"


def test_month_view_rolls_stale_day_without_any_write_call(tmp_path):
    """V2：month_view() 是面板第二个读面，同样必须触发滚动（双入口一致）。

    注意不能直接再调 snapshot() 观察——那会混入 snapshot 自身的 roll，造成变异假绿。
    这里直接读 month_view 调用后的内存账本状态（同模块白盒），精确隔离本入口。
    """
    p, yesterday = _stale_day_ledger(tmp_path)
    u = UsageStats(p)
    u.month_view()  # 纯派生读，无任何写调用
    today = __import__("datetime").datetime.now().astimezone().strftime("%Y-%m-%d")
    assert u._data["day"] == today, \
        "month_view 未触发跨天滚动 day，读面双入口不一致"
    assert u._data["today_req"] == 0 and u._data["today_tokens"] == 0, \
        "month_view 未触发跨天归零，读面双入口不一致"
    assert u._dirty, "month_view 滚动后须置脏，供后续 flush 落盘"


def test_same_day_snapshot_does_not_clear_today(tmp_path):
    """V4：防误伤——同日账本 snapshot 不得归零（只读不能把真实今日用量清掉）。"""
    p = tmp_path / "usage.json"
    today = __import__("datetime").datetime.now().astimezone().strftime("%Y-%m-%d")
    p.write_text(json.dumps({"day": today, "today_req": 7, "today_tokens": 88,
                             "total_req": 7, "total_tokens": 88,
                             "since": "2026-11-22T00:00:00+08:00"}), encoding="utf-8")
    u = UsageStats(p)
    s = u.snapshot()
    assert s["day"] == today and s["today_req"] == 7 and s["today_tokens"] == 88, \
        "同日账本被误归零，真实今日用量丢失"
