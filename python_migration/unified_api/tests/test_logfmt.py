"""S3 门禁：LOGFMT-* 14 条 golden 全绿 + Go trimspace 边界补充。"""

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from python_migration.unified_api import logfmt  # noqa: E402

_GOLDEN = Path(__file__).resolve().parents[1] / "golden" / "logfmt.json"


def _golden_cases():
    with _GOLDEN.open(encoding="utf-8") as fh:
        return json.load(fh)["cases"]


def test_golden_count():
    assert len(_golden_cases()) == 14


@pytest.mark.parametrize("case", _golden_cases(), ids=lambda c: c["case_id"])
def test_logfmt_golden(case):
    fn = getattr(logfmt, case["input"]["fn"])
    kwargs = case["input"]["args"]
    got = fn(*[] , **kwargs) if isinstance(kwargs, dict) else fn(*kwargs)
    assert got == case["expected"]["result"], (
        f"{case['case_id']} ({case['source_go_test']['test']}): "
        f"got {got!r} want {case['expected']['result']!r}"
    )


def test_truncate_n_zero():
    assert logfmt.truncate("abcdef", 0) == ""


def test_trimspace_go_set_not_python_set():
    # Go unicode.IsSpace 不含 U+001C；Python str.strip() 会误删它。
    assert logfmt.truncate("\x1cabc\x1c", 10) == "\x1cabc\x1c"
    assert logfmt.truncate("\u00a0abc\u00a0", 10) == "abc"


def test_rune_width_switch_not_unicodedata():
    # Go 表：0x303F 排除、0x2329 宽、控制字符 0、emoji 宽。
    assert logfmt.rune_width(0x303F) == 1
    assert logfmt.rune_width(0x2329) == 2
    assert logfmt.rune_width(0x00) == 0
    assert logfmt.rune_width(0x1F600) == 2
    assert logfmt.rune_width(0x1100) == 2
    assert logfmt.rune_width(0x10FF) == 1
