"""步骤 1 判据：签到流水双写者（checkin.json + usage_checkin.jsonl）与 Go 写者同构。

对拍基准：
- Go `internal/server/checkin_history.go`（CheckinHistoryStore：version=1、7 天/200 条
  双条件裁剪、同目录 tmp+rename 原子写、损坏文件改名留证、results 恒 []）；
- Go `internal/dbserver/checkin.go:15-22/58-68`（checkinResult 行 + JSONL append）。
消费方契约：`panel/checkin_api.checkin_history_payload`（records 原样回放）与
`panel/index.html:2124`（doubao_log.records 按 {name,status,ts} 渲染）。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from python_migration.unified_api.scheduler.checkin_history import (
    MAX_KEEP,
    CheckinHistoryStore,
    append_checkin_log,
    format_rfc3339,
)

_CST = timezone(timedelta(hours=8))


def _sample_report() -> dict:
    """Go CheckinReport→CheckinRecord 同构样例（字段集与 data/checkin.json 真实记录一致）。"""
    return {
        "total": 4, "ok": 1, "already": 1, "fail": 1, "skipped": 1,
        "results": [
            {"uid": "2c4fd65c-d662-4d34-a395-7a64b8a3ca52", "nickname": "岁岁平安",
             "realm": "cn", "status": "ok", "credits": 1453},
            {"uid": "65b0a116-7ea9-403e-a10d-cd5f4153705b", "nickname": "问不出",
             "realm": "cn", "status": "already"},
            {"uid": "codearts:hw030609214626850", "nickname": "hw030609214626850",
             "provider": "codearts", "status": "fail", "detail": "签到失败: boom"},
            {"uid": "d65e07e4", "nickname": "183****1645", "status": "skipped",
             "detail": "disabled"},
        ],
    }


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s)


# ---- 落盘形态（对齐 Go 写者 + 现存 data/checkin.json）----

def test_append_roundtrip_fields_match_go_shape(tmp_path: Path) -> None:
    fp = tmp_path / "data" / "checkin.json"
    st = CheckinHistoryStore(str(fp))
    st.append(_sample_report(), _dt("2026-12-05T09:00:00.123456+08:00"),
              _dt("2026-12-05T09:00:02.654321+08:00"))
    doc = json.loads(fp.read_bytes())
    assert doc["version"] == 1
    assert len(doc["records"]) == 1
    rec = doc["records"][0]
    assert list(rec.keys()) == ["started_at", "finished_at", "total", "ok", "already",
                                "fail", "skipped", "results"]
    assert rec["total"] == 4 and rec["ok"] == 1 and rec["already"] == 1
    assert rec["fail"] == 1 and rec["skipped"] == 1
    res = rec["results"]
    assert res[0]["uid"].startswith("2c4fd65c") and res[0]["credits"] == 1453
    assert res[0]["realm"] == "cn" and "detail" not in res[0]       # 成功不填 detail
    assert res[1]["status"] == "already" and "credits" not in res[1]
    assert res[2]["provider"] == "codearts" and res[2]["detail"] == "签到失败: boom"
    assert rec["started_at"].startswith("2026-12-05T09:00:00")      # RFC3339 + 时区
    assert "+08:00" in rec["started_at"]


def test_results_null_becomes_empty_list(tmp_path: Path) -> None:
    fp = tmp_path / "checkin.json"
    st = CheckinHistoryStore(str(fp))
    rep = _sample_report()
    rep["results"] = None
    st.append(rep, _dt("2026-12-05T09:00:00+08:00"), _dt("2026-12-05T09:00:01+08:00"))
    rec = json.loads(fp.read_bytes())["records"][0]
    assert rec["results"] == []  # Go: nil → []，前端 .map 不炸


def test_load_existing_go_written_file_preserves_raw_strings(tmp_path: Path) -> None:
    """现存 Go 写的 7 位小数时间戳原样保留（不被 Python 重排版）。"""
    fp = tmp_path / "checkin.json"
    go_line = ("{\"version\":1,\"records\":[{\"started_at\":\"2026-11-29T09:00:00.6974408+08:00\","
               "\"finished_at\":\"2026-11-29T09:00:01.3995204+08:00\",\"total\":1,\"ok\":1,"
               "\"already\":0,\"fail\":0,\"skipped\":0,\"results\":[]}]}")
    fp.write_text(go_line, encoding="utf-8")
    st = CheckinHistoryStore(str(fp))
    st.load()
    st.append(_sample_report(), _dt("2026-12-05T09:00:00+08:00"),
              _dt("2026-12-05T09:00:01+08:00"))
    recs = json.loads(fp.read_bytes())["records"]
    assert recs[0]["started_at"] == "2026-11-29T09:00:00.6974408+08:00"  # 原样
    assert recs[1]["total"] == 4


def test_corrupt_file_renamed_not_silently_overwritten(tmp_path: Path) -> None:
    fp = tmp_path / "checkin.json"
    fp.write_text("{not json", encoding="utf-8")
    st = CheckinHistoryStore(str(fp))
    st.load()
    assert st.snapshot() == []
    st.append(_sample_report(), _dt("2026-12-05T09:00:00+08:00"),
              _dt("2026-12-05T09:00:01+08:00"))
    # 损坏内容改名留证（Go：绝不静默覆盖），新文件从空历史开始
    baks = list(tmp_path.glob("checkin.json.corrupt-*"))
    assert len(baks) == 1 and baks[0].read_text(encoding="utf-8") == "{not json"
    assert len(json.loads(fp.read_bytes())["records"]) == 1


def test_missing_file_is_empty_not_error(tmp_path: Path) -> None:
    st = CheckinHistoryStore(str(tmp_path / "nope.json"))
    st.load()
    assert st.snapshot() == []


# ---- 裁剪（Go pruneCheckinRecords 双条件）----

def test_prune_drops_records_older_than_7_days(tmp_path: Path) -> None:
    fp = tmp_path / "checkin.json"
    st = CheckinHistoryStore(str(fp))
    old = _dt("2026-11-20T09:00:00+08:00")
    st.append(_sample_report(), old, old + timedelta(seconds=1))
    st.append(_sample_report(), _dt("2026-12-05T09:00:00+08:00"),
              _dt("2026-12-05T09:00:01+08:00"))
    recs = json.loads(fp.read_bytes())["records"]
    assert len(recs) == 1
    assert recs[0]["started_at"].startswith("2026-12-05")


def test_prune_caps_at_max_keep_from_head(tmp_path: Path) -> None:
    fp = tmp_path / "checkin.json"
    st = CheckinHistoryStore(str(fp))
    base = _dt("2026-12-05T00:00:00+08:00")
    for i in range(MAX_KEEP + 10):
        t = base + timedelta(seconds=i)
        st.append(_sample_report(), t, t + timedelta(seconds=1))
    recs = json.loads(fp.read_bytes())["records"]
    assert len(recs) == MAX_KEEP
    assert recs[-1]["started_at"] == format_rfc3339(base + timedelta(seconds=MAX_KEEP + 9))


# ---- 原子写与并发 ----

def test_concurrent_appends_never_tear_file(tmp_path: Path) -> None:
    fp = tmp_path / "checkin.json"
    st = CheckinHistoryStore(str(fp))
    base = _dt("2026-12-05T09:00:00+08:00")

    def _one(i: int) -> None:
        t = base + timedelta(milliseconds=i)
        st.append(_sample_report(), t, t + timedelta(milliseconds=1))

    threads = [threading.Thread(target=_one, args=(i,)) for i in range(20)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    doc = json.loads(fp.read_bytes())  # 全程可解析 = 无撕裂
    assert len(doc["records"]) == 20


# ---- 豆包流水行（dbserver checkinResult 同构）----

def test_append_checkin_log_line_shape(tmp_path: Path) -> None:
    fp = tmp_path / "usage_checkin.jsonl"
    append_checkin_log(str(fp), {"name": "web-7f70686f", "status": "error",
                                 "message": "签到被拒（710010702）：不重试", "ts": 1795913998})
    append_checkin_log(str(fp), {"name": "local-225d1f7a", "status": "ok",
                                 "message": "领取 100 积分", "reward": "100", "days": 3,
                                 "ts": 1795914000})
    lines = fp.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    a, b = json.loads(lines[0]), json.loads(lines[1])
    assert a == {"name": "web-7f70686f", "status": "error",
                 "message": "签到被拒（710010702）：不重试", "ts": 1795913998}
    assert b["reward"] == "100" and b["days"] == 3  # omitempty 字段有值才在
    # 键序与 Go struct 序一致：name,status,message,reward?,days?,ts
    assert list(b.keys()) == ["name", "status", "message", "reward", "days", "ts"]


def test_append_checkin_log_omits_empty_optional_fields(tmp_path: Path) -> None:
    fp = tmp_path / "usage_checkin.jsonl"
    append_checkin_log(str(fp), {"name": "main", "status": "no_campaign",
                                 "message": "当前无可用签到活动", "ts": 3000})
    line = json.loads(fp.read_text(encoding="utf-8").splitlines()[0])
    assert list(line.keys()) == ["name", "status", "message", "ts"]
    assert "reward" not in line and "days" not in line


# ---- 时间格式（Go RFC3339Nano 尾零裁剪语义）----

def test_format_rfc3339_trims_trailing_fraction_zeros() -> None:
    assert format_rfc3339(_dt("2026-12-05T09:00:00.714676+08:00")) == "2026-12-05T09:00:00.714676+08:00"
    assert format_rfc3339(_dt("2026-12-05T09:00:00.500000+08:00")) == "2026-12-05T09:00:00.5+08:00"
    assert format_rfc3339(_dt("2026-12-05T09:00:00+08:00")) == "2026-12-05T09:00:00+08:00"
