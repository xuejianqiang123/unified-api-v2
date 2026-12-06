"""步骤 4 判据 B：豆包红线守卫链（scheduler/doubao_checkin.py，与 wb2a_compensate 逐条对齐）。

红线矩阵：已签不写 / detail 读失败不写 / 未签写一次 / 写后回读 true 才 ok /
710010702 fail-stop / **当日已尝试跨进程持久 skip**。

🔴 失效点注入：把「写后回读」放宽为「写 200 即 ok」→ 红；当日状态不持久（内存版）→ 跨进程用例红。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from python_migration.unified_api.scheduler.doubao_checkin import (
    DayGate,
    DoubaoCheckin,
    DoubaoOutcome,
    make_extra_checkin,
)

_CST = timezone(timedelta(hours=8))
_NOW = datetime(2026, 12, 5, 9, 0, 0, tzinfo=_CST)


class _Scenario:
    """detail_fn / checkin_fn 的脚本化假桩。"""

    def __init__(self):
        self.detail_script = []   # 依次弹出：dict=正常 / ("ERR", msg)=读失败
        self.checkin_script = []  # 依次弹出 (outcome, detail)
        self.detail_calls = 0
        self.checkin_calls = 0

    def detail_fn(self, cookie):
        self.detail_calls += 1
        item = self.detail_script.pop(0) if self.detail_script else {"has_sign": True, "checked_in": False}
        if isinstance(item, tuple):
            return None, item[1]
        return item, ""

    def checkin_fn(self, cookie):
        self.checkin_calls += 1
        return self.checkin_script.pop(0) if self.checkin_script else (DoubaoOutcome.OK, "days=3 reward=100")


def _runner(tmp_path, scen=None, now=_NOW):
    scen = scen or _Scenario()
    gate = DayGate(str(tmp_path / "state"), now_fn=lambda: now)
    r = DoubaoCheckin(detail_fn=scen.detail_fn, checkin_fn=scen.checkin_fn, gate=gate)
    return r, scen, gate


def test_already_signed_does_not_write(tmp_path):
    scen = _Scenario()
    scen.detail_script = [{"has_sign": True, "checked_in": True}]
    r, scen, _ = _runner(tmp_path, scen)
    outcome, detail = r.run_one("web-1", "cookie")
    assert outcome == DoubaoOutcome.ALREADY
    assert scen.checkin_calls == 0      # 🔴 已签不写


def test_detail_read_failure_does_not_write(tmp_path):
    scen = _Scenario()
    scen.detail_script = [("ERR", "http 500")]
    r, scen, _ = _runner(tmp_path, scen)
    outcome, detail = r.run_one("web-1", "cookie")
    assert outcome == DoubaoOutcome.SKIPPED
    assert "no blind checkin" in detail
    assert scen.checkin_calls == 0      # 🔴 detail 读失败不写


def test_unchecked_writes_once(tmp_path):
    scen = _Scenario()
    scen.detail_script = [{"has_sign": True, "checked_in": False},
                          {"has_sign": True, "checked_in": True}]   # 写后回读 true
    scen.checkin_script = [(DoubaoOutcome.OK, "days=3 reward=100")]
    r, scen, _ = _runner(tmp_path, scen)
    outcome, _ = r.run_one("web-1", "cookie")
    assert outcome == DoubaoOutcome.OK
    assert scen.checkin_calls == 1      # 只写一次


def test_write_200_but_readback_false_is_confirming_not_ok(tmp_path):
    """🔴 失效点：放宽「写后回读」为「写 200 即 ok」→ 本用例红。"""
    scen = _Scenario()
    scen.detail_script = [{"has_sign": True, "checked_in": False},
                          {"has_sign": True, "checked_in": False}]   # 回读仍 false
    scen.checkin_script = [(DoubaoOutcome.OK, "days=3 reward=100")]
    r, scen, _ = _runner(tmp_path, scen)
    outcome, _ = r.run_one("web-1", "cookie")
    assert outcome == DoubaoOutcome.CONFIRMING   # 写成功 ≠ ok，必须回读 true
    assert outcome != DoubaoOutcome.OK


def test_710010702_fail_stop(tmp_path):
    scen = _Scenario()
    scen.detail_script = [{"has_sign": True, "checked_in": False}]
    scen.checkin_script = [(DoubaoOutcome.FAIL, "710010702 服务端拒绝（未根治）：不重试")]
    r, scen, gate = _runner(tmp_path, scen)
    outcome, detail = r.run_one("web-1", "cookie")
    assert outcome == DoubaoOutcome.FAIL
    assert "710010702" in detail
    # 当日闸已记：后续不再打
    assert gate.attempted("doubao", "web-1")
    scen.detail_script = [{"has_sign": True, "checked_in": False}]
    outcome2, _ = r.run_one("web-1", "cookie")
    assert outcome2 == DoubaoOutcome.SKIPPED
    assert scen.checkin_calls == 1      # 全程只写一次


def test_day_gate_persists_across_processes(tmp_path):
    """🔴 失效点：当日状态不持久（内存版）→ 跨进程用例红。"""
    scen = _Scenario()
    scen.detail_script = [{"has_sign": True, "checked_in": False}]
    scen.checkin_script = [(DoubaoOutcome.FAIL, "710010702 服务端拒绝")]
    r, scen, _ = _runner(tmp_path, scen)
    r.run_one("web-1", "cookie")

    # 新进程（新 DayGate 实例，同一 state 目录）→ 必须仍记得当日已尝试。
    scen2 = _Scenario()
    scen2.detail_script = [{"has_sign": True, "checked_in": False}]
    r2, scen2, gate2 = _runner(tmp_path, scen2)
    assert gate2.attempted("doubao", "web-1")   # 从文件恢复
    outcome, detail = r2.run_one("web-1", "cookie")
    assert outcome == DoubaoOutcome.SKIPPED
    assert scen2.checkin_calls == 0


def test_mstoken_missing_refuses_write(tmp_path):
    scen = _Scenario()
    r, scen, _ = _runner(tmp_path, scen)
    outcome, detail = r.run_one("web-1", "cookie", has_mstoken=False)
    assert outcome == DoubaoOutcome.SKIPPED
    assert "msToken" in detail
    assert scen.checkin_calls == 0


def test_extra_checkin_maps_outcomes():
    scen = _Scenario()
    scen.detail_script = [{"has_sign": True, "checked_in": True}]
    gate = DayGate(os.path.join(os.environ.get("TEMP", "/tmp"), "dbgate-x"), now_fn=lambda: _NOW)
    r = DoubaoCheckin(detail_fn=scen.detail_fn, checkin_fn=scen.checkin_fn, gate=gate)
    extra = make_extra_checkin(r, [{"name": "web-1", "cookie": "c"}])
    out = extra()
    assert len(out) == 1
    assert out[0].uid == "doubao:web-1"
    assert out[0].status == "already"
