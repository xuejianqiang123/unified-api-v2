"""golden 数据完整性真实单测（只校验数据，不执行任何业务函数）。

本文件不是「对拍测试」：阶段 1 接入 Python 实现后才会新增对拍 runner。
当前校验的目标是保证 golden 文件可作为稳定输入被后续 runner 消费。
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

import pytest

GOLDEN_PATH = Path(__file__).resolve().parent / "golden" / "phase0_pure_functions.json"
REQUIRED_FIELDS = (
    "case_id",
    "behavior",
    "input",
    "expected",
    "source_go_test",
    "requires_virtual_clock",
)
EXPECTED_COUNTS = {
    "SRV-S01": 8,
    "SRV-S03": 2,
    "SRV-S05": 1,
    "RLY-Q07": 1,
    "RLY-Q08": 3,
    "SCH-J": 8,
    "SCH-P04": 4,
}
TOTAL_CASES = sum(EXPECTED_COUNTS.values())


@pytest.fixture(scope="module")
def golden() -> dict[str, Any]:
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def cases(golden: dict[str, Any]) -> list[dict[str, Any]]:
    return golden["cases"]


def group_of(case_id: str) -> str:
    for prefix in (
        "SRV-S01.",
        "SRV-S03.",
        "SRV-S05.",
        "RLY-Q07.",
        "RLY-Q08.",
        "SCH-P04.",
    ):
        if case_id.startswith(prefix):
            return prefix[:-1]
    if re.fullmatch(r"SCH-J\d{2}", case_id):
        return "SCH-J"
    return case_id  # 未知前缀会被计数断言判失败


def walk_constraints(node: Any, path: str = "expected") -> Iterator[tuple[str, dict[str, Any]]]:
    if isinstance(node, dict):
        if "op" in node:
            yield path, node
        for key, value in node.items():
            yield from walk_constraints(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk_constraints(value, f"{path}[{index}]")


def test_golden_file_has_expected_shape(golden: dict[str, Any], cases: list[dict[str, Any]]) -> None:
    assert golden["schema_version"] == 1
    assert golden["language_neutral"] is True
    assert isinstance(golden["source_document"], str) and golden["source_document"]
    assert isinstance(cases, list)
    assert len(cases) == TOTAL_CASES == 27


def test_case_ids_are_unique_and_well_formed(cases: list[dict[str, Any]]) -> None:
    ids = [case["case_id"] for case in cases]
    assert len(ids) == len(set(ids))
    assert all(re.fullmatch(r"[A-Z]{3,4}-[A-Z]\d{2}(\.\d+)?", case_id) for case_id in ids)


def test_every_case_has_required_fields(cases: list[dict[str, Any]]) -> None:
    for case in cases:
        case_id = case.get("case_id", "<missing>")
        for field_name in REQUIRED_FIELDS:
            assert field_name in case, f"{case_id} 缺字段 {field_name}"
        assert isinstance(case["behavior"], str) and case["behavior"]
        assert isinstance(case["input"], dict) and case["input"]
        assert isinstance(case["expected"], dict) and case["expected"]
        assert case["requires_virtual_clock"] is False  # 首批全为纯函数

        source = case["source_go_test"]
        assert isinstance(source, dict)
        for key in ("file", "test", "case", "inventory_id"):
            assert isinstance(source.get(key), str) and source[key], (
                f"{case_id}.source_go_test.{key} 缺失"
            )
        assert source["inventory_id"] == case_id.split(".")[0]


def test_group_counts_match_inventory(cases: list[dict[str, Any]]) -> None:
    assert Counter(group_of(case["case_id"]) for case in cases) == Counter(EXPECTED_COUNTS)


def test_constraint_ops_are_known_and_well_formed(
    golden: dict[str, Any], cases: list[dict[str, Any]]
) -> None:
    allowed = set(golden["constraint_ops"])
    seen = 0
    for case in cases:
        for path, constraint in walk_constraints(case["expected"], case["case_id"]):
            seen += 1
            assert constraint["op"] in allowed, f"{path}: 未知 op"
            assert isinstance(constraint.get("field"), str) and constraint["field"]
            op = constraint["op"]
            if op in ("eq", "ne", "gte", "gt", "lte", "lt"):
                assert "value" in constraint or "value_ref" in constraint, path
            elif op == "in_range":
                assert "min" in constraint and "max_exclusive" in constraint, path
                assert constraint["min"] < constraint["max_exclusive"], path
            elif op in ("all_equal", "all_distinct"):
                # all_equal：字段内所有取值相等（value 可选，用于断言都等于某固定值）
                pass
            elif op == "count_gte":
                assert "value" in constraint, path
    assert seen > 0  # 防止约束遍历逻辑失效造成假绿
