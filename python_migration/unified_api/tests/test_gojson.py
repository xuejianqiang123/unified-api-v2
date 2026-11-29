"""S2 门禁：gojson codec 与 Go 录流字节级 diff=0。

golden 路径相对本文件解析，保证从任意 CWD 运行 pytest 都能 import 与读取。
"""

import base64
import json
import sys
from pathlib import Path

# 从任意 CWD 可 import：把仓库根加入 sys.path。
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from python_migration.unified_api import gojson  # noqa: E402

_GOLDEN = Path(__file__).resolve().parents[1] / "golden" / "prompt.json"


def _codec_cases():
    with _GOLDEN.open(encoding="utf-8") as fh:
        return json.load(fh)["codec_cases"]


def test_codec_cases_count():
    assert len(_codec_cases()) == 10


def test_gojson_matches_go_bytes():
    """每条 codec case：gojson.loads(value_json) → dumps == Go json.Marshal 字节。"""
    for case in _codec_cases():
        value_json = case["input"]["value_json"]
        want = base64.b64decode(case["expected"]["body_b64"])
        got = gojson.dumps(gojson.loads(value_json))
        assert got == want, (
            f"{case['case_id']}: got {got!r} want {want!r}"
        )


def test_guard_returns_original_bytes_object():
    """守卫语义：解析失败不产生新 bytes（由调用方返回原对象，这里验证 loads 抛错）。"""
    import pytest

    with pytest.raises(json.JSONDecodeError):
        gojson.loads(b"{not valid json")


def test_float_thresholds_are_go_not_python():
    """Go 阈值：1e-6 用定点、1e21 用指数、1e-7 去前导零。"""
    assert gojson.dumps(gojson.loads("1e-6")) == b"0.000001"
    assert gojson.dumps(gojson.loads("1e21")) == b"1e+21"
    assert gojson.dumps(gojson.loads("1e-7")) == b"1e-7"
    assert gojson.dumps(gojson.loads("1000.0")) == b"1000"
    assert gojson.dumps(gojson.loads("0")) == b"0"


def test_html_escape_not_double():
    got = gojson.dumps({"s": "<a>& \u2028 \u2029 \\u003c"})
    assert got == b'{"s":"\\u003ca\\u003e\\u0026 \\u2028 \\u2029 \\\\u003c"}'


def test_surrogate_sanitized_like_go():
    assert gojson.loads('{"s":"\\ud800"}') == {"s": "\ufffd"}


def test_sorted_keys_utf8_order():
    assert gojson.dumps({"中": 1, "a": 2, "A": 3}) == (
        '{"A":3,"a":2,"中":1}'.encode("utf-8")
    )


# ---- G2：MarshalIndent 逐字节对拍 ----

_INDENT_GOLDEN = Path(__file__).resolve().parents[1] / "golden" / "gojson_indent.json"


def _indent_cases():
    with _INDENT_GOLDEN.open(encoding="utf-8") as fh:
        doc = json.load(fh)
    assert doc["indent"] == "  "
    return doc["cases"]


def test_indent_golden_count_and_schema():
    assert len(_indent_cases()) == 8


def test_indent_matches_go_marshalindent_bytes():
    """每条 case：gojson.loads(compact) → dumps(indent="  ") == Go MarshalIndent 字节。"""
    for case in _indent_cases():
        want = base64.b64decode(case["expected_b64"])
        got = gojson.dumps(gojson.loads(case["input_json"]), indent="  ")
        assert got == want, (
            f"{case['case_id']}: got {got.decode('utf-8')!r}\n"
            f"want {want.decode('utf-8')!r}"
        )


def test_indent_has_no_trailing_newline_and_uses_colon_space():
    got = gojson.dumps({"a": 1, "b": {"c": [1, 2]}}, indent="  ")
    assert not got.endswith(b"\n")
    assert got == ('{\n  "a": 1,\n  "b": {\n    "c": [\n      1,\n      2\n    ]\n  }\n}').encode()


def test_compact_path_unchanged_no_regression():
    """阶段 1 69 case 依赖紧凑路径，加 indent 参数不得改变默认输出。"""
    assert gojson.dumps({"b": 2, "a": 1}) == b'{"a":1,"b":2}'
    assert gojson.dumps([]) == b"[]" and gojson.dumps({}) == b"{}"
