"""聊天链 token 账本提取判据（L5）。

机械纪律锚点：
- 生产 DispatchOutcome 只带 body、不带 chunks；usage 必须能从 SSE body 的
  data 帧取值（末帧 total_tokens），不得把整条流当单个 JSON 解析。
- 无 usage / 非流式 JSON 语义保持不变：缺失不计（不编造），JSON 仍可解析。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import chat_core, prod_dispatch  # noqa: E402

SSE_WITH_USAGE = (
    b'data: {"id":"c1","choices":[{"index":0,"delta":{"role":"assistant"},'
    b'"finish_reason":null}]}\n\n'
    b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"hi"},'
    b'"finish_reason":"stop"}],"usage":{"prompt_tokens":778,'
    b'"completion_tokens":60,"total_tokens":838}}\n\n'
    b'data: [DONE]\n\n')

SSE_NO_USAGE = (
    b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"hi"},'
    b'"finish_reason":"stop"}]}\n\n'
    b'data: [DONE]\n\n')

JSON_WITH_USAGE = (b'{"choices":[{"message":{"content":"x"},"finish_reason":"stop"}],'
                   b'"usage":{"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}}')


class FakeUsage:
    def __init__(self) -> None:
        self.tokens: list[int] = []

    def add_tokens(self, tokens: int) -> None:
        self.tokens.append(tokens)


def test_extract_usage_from_sse_body_without_chunks():
    """回归：生产 DispatchOutcome 无 chunks，必须从整段 SSE 切帧后取 usage。"""
    u = chat_core._extract_usage(SSE_WITH_USAGE, ())
    assert u is not None
    assert u["total_tokens"] == 838
    assert u["prompt_tokens"] == 778
    assert u["completion_tokens"] == 60


def test_observe_adds_tokens_from_sse_body_without_chunks():
    """回归：_observe 必须把 SSE 末帧 total_tokens 送入 usage 账本。"""
    usage = FakeUsage()
    outcome = prod_dispatch.DispatchOutcome(
        200, {"Content-Type": ["text/event-stream"]}, SSE_WITH_USAGE,
        "trae", "glm-5.3")
    chat_core._observe(None, usage, "glm-5.3", True, time.monotonic(), 200, outcome)
    assert usage.tokens == [838]


def test_extract_usage_sse_without_usage_stays_none():
    """反例：SSE 无 usage 帧仍返回 None（缺失≠0，不编造）。"""
    assert chat_core._extract_usage(SSE_NO_USAGE, ()) is None


def test_extract_usage_non_stream_json_unchanged():
    """兼容：非流式整段 JSON usage 的旧口径不变。"""
    u = chat_core._extract_usage(JSON_WITH_USAGE, ())
    assert u is not None and u["total_tokens"] == 3
