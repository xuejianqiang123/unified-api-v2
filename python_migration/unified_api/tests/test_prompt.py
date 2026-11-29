"""S6 门禁：PROMPT-* 21 条全绿 + Load 注入 + DEGRADED 逐字。"""

import base64
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from python_migration.unified_api import gojson, prompt  # noqa: E402

_GOLDEN = Path(__file__).resolve().parents[1] / "golden" / "prompt.json"


def _golden():
    with _GOLDEN.open(encoding="utf-8") as fh:
        return json.load(fh)


def _cases():
    return _golden()["cases"]


def test_golden_count():
    assert len(_cases()) == 21


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["case_id"])
def test_prompt_golden(case):
    body = base64.b64decode(case["input"]["body_b64"])
    sp = case["input"]["system_prompt"]
    fn = prompt.rewrite if case["input"]["fn"] == "rewrite" else prompt.append
    out = fn(body, sp)

    if case["expected"].get("raw_equals_input") is True:
        # 守卫分支：原 bytes 对象逐字节相等且对象身份不变。
        assert out is body, f"{case['case_id']}: 守卫必须返回原 bytes 对象"
        assert out == body
    else:
        want = base64.b64decode(case["expected"]["body_b64"])
        # 门禁口径：解析后结构相等。
        assert gojson.loads(out) == gojson.loads(want), (
            f"{case['case_id']} ({case['source_go_test']['test']}): 结构不等"
        )
        # 更强约束：本实现对拍做到字节级相等。
        assert out == want, f"{case['case_id']}: 字节级 diff，got {out!r} want {want!r}"


def test_degraded_exact():
    assert prompt.DEGRADED == (
        "You are a helpful assistant. Respond in the user's language, "
        "follow the user's instructions, and be direct and concise."
    )


def test_load_embedded_default_has_trailing_newline():
    default = base64.b64decode(_golden()["embedded_default_b64"]).decode("utf-8")
    assert default.endswith("\n")
    assert prompt.load("custom", "", embedded_default=default) == default
    # mode 纯透传不参与逻辑。
    assert prompt.load("passthrough", "", embedded_default=default) == default


def test_load_reader_override_and_fail_fast():
    assert prompt.load("custom", "any.md", reader=lambda _: "自定义人格".encode()) == "自定义人格"

    def missing(_):
        raise OSError("file not found")

    with pytest.raises(prompt.PromptLoadError) as ei:
        prompt.load("custom", "/nonexistent/promp.md", reader=missing)
    assert str(ei.value) == "prompt file /nonexistent/promp.md: file not found"
