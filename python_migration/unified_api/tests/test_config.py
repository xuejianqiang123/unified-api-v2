"""S4 门禁：SCHED-* 12 条 golden 全绿 + issue #49 哨兵边界。"""

import json
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from python_migration.unified_api import config  # noqa: E402

_GOLDEN = Path(__file__).resolve().parents[1] / "golden" / "schedule.json"


def _golden_cases():
    with _GOLDEN.open(encoding="utf-8") as fh:
        return json.load(fh)["cases"]


def _apply(case):
    inp = case["input"]
    base = config.default_schedule() if inp["base"] == "default" else config.Schedule()
    s = config.schedule_from_json(inp["overlay"], base)
    if inp["normalize"]:
        config.normalize(s)
    return s


def test_golden_count():
    assert len(_golden_cases()) == 12


@pytest.mark.parametrize("case", _golden_cases(), ids=lambda c: c["case_id"])
def test_schedule_golden(case):
    expected = case["expected"]
    if "error" in expected:
        with pytest.raises(ValueError) as ei:
            _apply(case)
        assert str(ei.value) == expected["error"], (
            f"{case['case_id']}: got {str(ei.value)!r} want {expected['error']!r}"
        )
        if "error_contains" in expected:
            assert expected["error_contains"] in str(ei.value)
    else:
        got = asdict(_apply(case))
        assert got == expected["schedule"], (
            f"{case['case_id']}: got {got!r} want {expected['schedule']!r}"
        )


def test_schedule_has_21_fields():
    assert len(asdict(config.Schedule())) == 21


def test_issue49_absent_vs_explicit_zero():
    absent = config.schedule_from_json({"retry_delay_minutes": 15})
    config.normalize(absent)
    explicit = config.schedule_from_json({"retry_delay_minutes": 15, "retry_max_per_day": 0})
    config.normalize(explicit)
    assert absent.retry_max_per_day == 1
    assert explicit.retry_max_per_day == 0


def test_null_semantics():
    s = config.schedule_from_json(
        {"checkin_enabled": None, "retry_max_per_day": None, "checkin_hours": None}
    )
    assert s.checkin_enabled is True  # bool null 保留
    assert s.retry_max_per_day == 1  # int null 保留
    assert s.checkin_hours is None  # slice null → nil
    config.normalize(s)
    assert s.checkin_hours == [9, 21]  # nil → 回落默认


def test_normalize_is_in_place():
    s = config.Schedule(activity_report_count=0)
    config.normalize(s)
    assert s.activity_report_count == 1
    assert s.checkin_hours == [9, 21]
