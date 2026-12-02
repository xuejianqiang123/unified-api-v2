"""请求流水读层单测（契约表四 §4.1/§4.2，v1.4）：行解析、过滤、排序、聚合、降级。

机械纪律锚点（v1.4 裁决后定案）：
- 坏行跳过不炸整读（read_rows 计数返回）；
- window.count = 有效行数（架构师 2026-11-30 裁决，契约 :356 正名，坏行不充数）；
- account/model/q 子串大小写不敏感（契约 :348），精确参数字节精确；
- avg_ms = int(x+0.5) half-up（防银行家舍入：2.5→3 不是 2）；
- items 行对象原样透传（不重命名、不补键、不补 model_name）。
"""
from __future__ import annotations

import json
from pathlib import Path

from python_migration.unified_api.panel.requests_reader import (
    WINDOW_CAPACITY, Filters, query, read_rows,
)


def _row(at="2026-11-30T10:00:00+08:00", provider="relay", model="m1", alias="a1",
         status=200, ms=100, stream=False, tokens=10, **extra) -> dict:
    d = {"at": at, "provider": provider, "model": model, "alias": alias,
         "status": status, "ms": ms, "stream": stream, "tokens": tokens}
    d.update(extra)
    return d


def _file(tmp_path: Path, rows: list, *, name: str = "activity.jsonl") -> Path:
    p = tmp_path / name
    body = "\n".join(
        r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in rows)
    p.write_text(body + "\n", encoding="utf-8")
    return p


# ---- 行解析（§4.1 九核心键 + 坏行容忍）----

def test_read_missing_file_empty_no_throw(tmp_path):
    rows, bad = read_rows(tmp_path / "nope.jsonl")
    assert rows == [] and bad == 0


def test_read_skips_bad_lines_counts(tmp_path):
    p = _file(tmp_path, [
        _row(),
        "{not json",                                  # 非 JSON
        json.dumps({"at": "x"}),                      # 缺核心键
        json.dumps(_row(status=True)),                # bool 冒充 int
        json.dumps(_row(stream="yes")),               # stream 非 bool
        json.dumps(_row(at="2026-11-30 10:00:00")),   # naive/非法 at
        json.dumps(_row(account=7)),                  # account 非 str
        _row(model="m2"),
    ])
    rows, bad = read_rows(p)
    assert bad == 6 and len(rows) == 2
    assert [r.obj["model"] for r in rows] == ["m1", "m2"]


def test_read_blank_lines_ignored(tmp_path):
    p = tmp_path / "activity.jsonl"
    p.write_text("\n" + json.dumps(_row()) + "\n\n", encoding="utf-8")
    rows, bad = read_rows(p)
    assert bad == 0 and len(rows) == 1


def test_read_optional_keys_ok(tmp_path):
    p = _file(tmp_path, [_row(account="acc-1", superseded=True,
                              failclass="auth")])
    rows, bad = read_rows(p)
    assert bad == 0 and rows[0].obj["superseded"] is True


# ---- 过滤（§4.2；子串不敏感 / 精确字节精确）----

def test_filter_provider_alias_exact_case_sensitive(tmp_path):
    p = _file(tmp_path, [_row(provider="relay", alias="Alias1")])
    f = Filters(provider="Relay")
    assert query(p, f, page=1, limit=10)["total"] == 0
    f = Filters(alias="alias1")
    assert query(p, f, page=1, limit=10)["total"] == 0
    f = Filters(provider="relay", alias="Alias1")
    assert query(p, f, page=1, limit=10)["total"] == 1


def test_filter_account_model_case_insensitive(tmp_path):
    p = _file(tmp_path, [_row(model="DeepSeek-Chat", account="User-42")])
    assert query(p, Filters(model="deepseek"), page=1, limit=10)["total"] == 1
    assert query(p, Filters(model="DEEPSEEK-CHAT"), page=1, limit=10)["total"] == 1
    assert query(p, Filters(account="user-4"), page=1, limit=10)["total"] == 1
    assert query(p, Filters(model="gpt"), page=1, limit=10)["total"] == 0


def test_filter_q_covers_account_model_alias_insensitive(tmp_path):
    p = _file(tmp_path, [
        _row(model="m1", alias="prod-A", account="acc-x"),
        _row(model="M2", alias="prod-B"),
    ])
    assert query(p, Filters(q="PROD-a"), page=1, limit=10)["total"] == 1   # alias
    assert query(p, Filters(q="m2"), page=1, limit=10)["total"] == 1       # model
    assert query(p, Filters(q="ACC-X"), page=1, limit=10)["total"] == 1    # account
    assert query(p, Filters(q="zzz"), page=1, limit=10)["total"] == 0


def test_filter_status_stream_superseded(tmp_path):
    p = _file(tmp_path, [
        _row(status=429, stream=True, superseded=True),
        _row(status=200),                       # 缺 superseded 键 = 非 true
    ])
    assert query(p, Filters(status=429), page=1, limit=10)["total"] == 1
    assert query(p, Filters(stream=True), page=1, limit=10)["total"] == 1
    assert query(p, Filters(superseded=True), page=1, limit=10)["total"] == 1
    # superseded=false = 只看非 superseded 行（含缺键历史行）
    assert query(p, Filters(superseded=False), page=1, limit=10)["total"] == 1


def test_filter_failclass_default_unclassified(tmp_path):
    p = _file(tmp_path, [
        _row(),                                  # 缺 failclass → unclassified
        _row(failclass="ok"),                    # 显式 ok
    ])
    assert query(p, Filters(failclass="unclassified"), page=1, limit=10)["total"] == 1
    # failclass=ok 排除缺键历史行（v1.4 口径）
    r = query(p, Filters(failclass="ok"), page=1, limit=10)
    assert r["total"] == 1 and "failclass" in r["items"][0]


def test_filter_since_until_inclusive(tmp_path):
    p = _file(tmp_path, [
        _row(at="2026-11-30T09:00:00+08:00", model="early"),
        _row(at="2026-11-30T10:00:00+08:00", model="mid"),
        _row(at="2026-11-30T11:00:00+08:00", model="late"),
    ])
    from datetime import datetime, timezone, timedelta
    tz = timezone(timedelta(hours=8))
    f = Filters(since=datetime(2026, 11, 30, 9, 0, tzinfo=tz),
                until=datetime(2026, 11, 30, 10, 0, tzinfo=tz))
    r = query(p, f, page=1, limit=10)
    assert r["total"] == 2                     # 闭区间：9:00 与 10:00 都收
    assert [i["model"] for i in r["items"]] == ["mid", "early"]  # desc


# ---- 排序 / 分页 ----

def test_sort_stable_same_at_by_row_order(tmp_path):
    p = _file(tmp_path, [
        _row(at="2026-11-30T10:00:00Z", model="first"),
        _row(at="2026-11-30T18:00:00+08:00", model="second"),   # 同刻不同字面
    ])
    r = query(p, Filters(), page=1, limit=10, sort="desc")
    assert [i["model"] for i in r["items"]] == ["first", "second"]  # 同刻保行号序
    r = query(p, Filters(), page=1, limit=10, sort="asc")
    assert [i["model"] for i in r["items"]] == ["first", "second"]


def test_pagination_has_more_and_items_passthrough(tmp_path):
    p = _file(tmp_path, [_row(at=f"2026-11-30T10:00:{i:02d}+08:00", model=f"m{i}",
                              account="acc", extra_field="keep") for i in range(5)])
    r = query(p, Filters(), page=2, limit=2, sort="asc")
    assert r["total"] == 5 and len(r["items"]) == 2 and r["hasMore"] is True
    assert [i["model"] for i in r["items"]] == ["m2", "m3"]
    # 行对象原样透传：不重命名、不补键、额外键保留
    assert r["items"][0]["extra_field"] == "keep" and "model_name" not in r["items"][0]
    r = query(p, Filters(), page=3, limit=2, sort="asc")
    assert len(r["items"]) == 1 and r["hasMore"] is False


# ---- summary（:349-358 公式钉死）----

def test_summary_window_ignores_filters_and_caps(tmp_path):
    p = _file(tmp_path, [_row(model=f"m{i}", provider="relay" if i % 2 else "trae")
                         for i in range(12)])
    r = query(p, Filters(provider="trae"), page=1, limit=50)
    assert r["total"] == 6                       # 过滤生效
    assert r["summary"]["window"] == {"count": 12, "capacity": WINDOW_CAPACITY}
    # 上限 500：造 501 行有效行
    p2 = _file(tmp_path, [_row(at=f"2026-11-30T10:{i // 60:02d}:{i % 60:02d}+08:00")
                          for i in range(501)], name="big.jsonl")
    r2 = query(p2, Filters(), page=1, limit=1)
    assert r2["summary"]["window"] == {"count": 500, "capacity": 500}


def test_summary_window_counts_valid_rows_only(tmp_path):
    p = _file(tmp_path, [_row(), _row(model="m2"), "{bad", json.dumps({"at": "x"})])
    r = query(p, Filters(), page=1, limit=10)
    assert r["summary"]["window"]["count"] == 2   # 坏行不充数（裁决①）


def test_summary_models_formula_avg_half_up(tmp_path):
    p = _file(tmp_path, [
        _row(provider="relay", model="m1", status=200, ms=2, tokens=10),
        _row(provider="relay", model="m1", status=500, ms=3, tokens=-1),
        _row(provider="relay", model="m1", status=302, ms=0, tokens=-5),
    ])
    m = query(p, Filters(), page=1, limit=10)["summary"]["models"]
    assert len(m) == 1
    g = m[0]
    assert g["requests"] == 3 and g["ok"] == 2 and g["fail"] == 1   # ok: 200≤s<400
    # avg = (2+3+0)/3 = 1.667 → 2；再验 2.5 half-up：ms=2+3 两行均值
    assert g["avg_ms"] == 2
    assert g["tokens"] == 10                        # -1/-5 不计（max(t,0)）
    p2 = _file(tmp_path, [_row(ms=2), _row(ms=3)], name="half.jsonl")
    g2 = query(p2, Filters(), page=1, limit=10)["summary"]["models"][0]
    assert g2["avg_ms"] == 3                        # 2.5→3（Python round(2.5)=2，钉死 half-up）


def test_summary_models_last_at_alias_by_latest_row(tmp_path):
    p = _file(tmp_path, [
        _row(provider="relay", model="m1", alias="old-alias",
             at="2026-11-30T10:00:00Z"),
        _row(provider="relay", model="m1", alias="new-alias",
             at="2026-11-30T18:00:00+08:00"),        # 同刻，行号大者胜
    ])
    g = query(p, Filters(), page=1, limit=10)["summary"]["models"][0]
    assert g["last_at"] == "2026-11-30T18:00:00+08:00"   # 原样透传（不归一化）
    assert g["alias"] == "new-alias"


def test_summary_models_grouping_and_sort(tmp_path):
    p = _file(tmp_path, [
        _row(provider="trae", model="x", alias="a"), _row(provider="trae", model="x", alias="a"),
        _row(provider="trae", model="y", alias="a"),
        _row(provider="relay", model="x", alias="a"),
    ])
    m = query(p, Filters(), page=1, limit=10)["summary"]["models"]
    # requests 降序；同数按 provider|model 字典序（relay|x < trae|y）
    assert [(g["provider"], g["model"], g["requests"]) for g in m] == [
        ("trae", "x", 2), ("relay", "x", 1), ("trae", "y", 1)]


def test_summary_models_on_filtered_set(tmp_path):
    p = _file(tmp_path, [
        _row(provider="relay", model="m1"), _row(provider="trae", model="m2"),
    ])
    m = query(p, Filters(provider="relay"), page=1, limit=10)["summary"]["models"]
    assert [(g["provider"], g["model"]) for g in m] == [("relay", "m1")]


# ---- 降级（:362-363）----

def test_query_missing_file_degraded_empty_payload(tmp_path):
    r = query(tmp_path / "gone.jsonl", Filters(), page=1, limit=50)
    assert r == {"items": [], "total": 0, "page": 1, "limit": 50, "hasMore": False,
                 "summary": {"window": {"count": 0, "capacity": WINDOW_CAPACITY},
                             "models": []}}


# ---- G7 旧读面一次改齐（行契约 v1.2 chars/key，拍板④A=补字段）----

def test_g7_chars_key_optional_old_rows_still_parse(tmp_path):
    # v1.2 新行（chars 恒写、key 非空）与旧行（v1.1 及更早无此二键）同读不炸。
    p = _file(tmp_path, [
        _row(chars=123, key="a1b2c3d4e5f60718"),
        _row(model="m2"),                          # 旧行：无 chars/key
    ])
    rows, bad = read_rows(p)
    assert bad == 0 and len(rows) == 2
    assert rows[0].obj["chars"] == 123 and rows[0].obj["key"] == "a1b2c3d4e5f60718"
    assert "chars" not in rows[1].obj and "key" not in rows[1].obj


def test_g7_chars_key_wrong_type_is_bad_row(tmp_path):
    # 键在则类型必须对（chars 非 int / bool 冒充 / key 非 str → 坏行跳过，account 口径同款）。
    p = _file(tmp_path, [
        _row(chars="123"),          # chars 非 int
        _row(chars=True),           # bool 冒充 int
        _row(key=123),              # key 非 str
        _row(chars=1),              # 唯一好行
    ])
    rows, bad = read_rows(p)
    assert bad == 3 and len(rows) == 1


def test_g7_summary_models_aggregates_chars_old_rows_zero(tmp_path):
    # chars 组内求和；旧行无键计 0（缺失≠负值）；tokens=-1 同款不计。
    p = _file(tmp_path, [
        _row(provider="relay", model="m1", chars=100, tokens=5),
        _row(provider="relay", model="m1", chars=50, tokens=3),
        _row(provider="relay", model="m1", tokens=-1),   # 旧行无 chars
    ])
    g = query(p, Filters(), page=1, limit=10)["summary"]["models"][0]
    assert g["chars"] == 150 and g["requests"] == 3 and g["tokens"] == 8
