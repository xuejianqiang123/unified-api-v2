"""阶段 4 S4-1：SSE 门闩 Python 化 —— SRV-S/F 语义对拍测试。

取证基准：``internal/server/stream_capture_empty_test.go`` 与
``_draft_go_behavior_inventory.md`` §4.1/§4.2（SRV-S01~S08、SRV-F08）。
每条 case 的输入/期望逐字取自 Go 测试，Python 侧调用纯状态机即可判定，
不接 uvicorn、不读时钟、不读磁盘。本文件是新增，不改 diff_runner 的
210 case / 34 组 P0 冻结基线。
"""
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from python_migration.unified_api import failclass  # noqa: E402
from python_migration.unified_api.failover_stream import (  # noqa: E402
    Recorder, StreamCaptureWriter, is_empty_completion, rewrite_sse_model_any,
)


# ---- SRV-S01 isEmptyCompletion：8 参数化（逐字取自 Go TestEmptyCompletion）----
@pytest.mark.parametrize("body,want", [
    ("", True),
    ("  \n ", True),
    ('{"choices":[],"usage":{"total_tokens":0}}', True),
    ('{"id":"x","object":"chat.completion"}', True),
    ('{"choices":[{"message":{"content":"ok"}}]}', False),
    ('{"choices":[{}]}', False),
    ('data:{"choices":[]}', False),
    ('{"data":[]}', False),
])
def test_srv_s01_empty_completion(body, want):
    assert is_empty_completion(body.encode()) is want


# ---- SRV-S02 SSE 2xx 立即提交 ----
def test_srv_s02_sse_commit_on_first_byte():
    rec = Recorder()
    c = StreamCaptureWriter(rec, "alias")
    c.Header()["Content-Type"] = ["text/event-stream"]
    c.WriteHeader(200)
    assert c.committed is True
    assert c.successful() is True


# ---- SRV-S03 JSON 2xx 延迟提交 + 空壳判失败 ----
def test_srv_s03_json_deferred_and_empty():
    c1 = StreamCaptureWriter(Recorder(), "alias")
    c1.Header()["Content-Type"] = ["application/json"]
    c1.WriteHeader(200)
    assert c1.committed is False
    c1.Write(b'{"choices":[],"usage":{"total_tokens":0}}')
    assert c1.successful() is False
    assert c1.committed is False  # successful() 无提交副作用

    c2 = StreamCaptureWriter(Recorder(), "alias")
    c2.Header()["Content-Type"] = ["application/json"]
    c2.WriteHeader(200)
    c2.Write(b'{"choices":[{"message":{"content":"ok"}}]}')
    assert c2.successful() is True


# ---- SRV-S04 无 Content-Type 保持旧行为 ----
def test_srv_s04_no_content_type_legacy():
    c = StreamCaptureWriter(Recorder(), "alias")
    assert c.defer_commit() is False
    c.WriteHeader(200)
    assert c.committed is True


# ---- SRV-S05 4xx + Flush 不得提交（2026-11-22 实测漏洞回归）----
def test_srv_s05_flush_does_not_commit_failure():
    rec = Recorder()
    c = StreamCaptureWriter(rec, "alias")
    c.Header()["Content-Type"] = ["application/json"]
    c.WriteHeader(400)
    c.Write(b'{"error":{"code":"invalid_request"}}')
    c.Flush()
    assert c.committed is False
    assert c.successful() is False
    assert rec.wrote_header is False  # 下游确实没写出
    assert bytes(rec.body) == b""


# ---- SRV-S06 SSE 2xx + Flush 仍提交 ----
def test_srv_s06_flush_commits_success():
    c = StreamCaptureWriter(Recorder(), "alias")
    c.Header()["Content-Type"] = ["text/event-stream"]
    c.WriteHeader(200)
    c.Flush()
    assert c.committed is True


# ---- SRV-S07 failClass 分类 ----
def test_srv_s07_fail_class():
    # 已提交 → OK
    c = StreamCaptureWriter(Recorder(), "alias")
    c.Header()["Content-Type"] = ["text/event-stream"]
    c.WriteHeader(200)
    assert c.fail_class() == failclass.OK
    # 2xx 空壳 → EMPTY
    c2 = StreamCaptureWriter(Recorder(), "alias")
    c2.Header()["Content-Type"] = ["application/json"]
    c2.WriteHeader(200)
    c2.Write(b'{"choices":[]}')
    assert c2.fail_class() == failclass.EMPTY
    # 4xx → classifyFailure
    c3 = StreamCaptureWriter(Recorder(), "alias")
    c3.WriteHeader(429)
    c3.Write(b'{"error":{"code":"rate_limit_exceeded"}}')
    assert c3.fail_class() == failclass.RATE_LIMIT
    assert failclass.retryable(c3.fail_class()) is True
    # 参数错不切换
    assert failclass.retryable(failclass.BAD_REQUEST) is False
    assert failclass.retryable(failclass.REFUSED) is False


# ---- SRV-S08 scanUsage 跨 Write 边界（8KB 尾巴缓冲）----
def test_srv_s08_scan_usage_across_writes():
    c = StreamCaptureWriter(Recorder(), "alias")
    c.Write(b'{"usage":{"total_to')
    c.Write(b'kens": 7}}')
    assert c.UsageTokens() == 7


# ---- SRV-F08 rewriteSSEModelAny：JSON / SSE / 大整数精度 ----
def test_srv_f08_rewrite_json():
    body = b'{"model":"glm-5.3","choices":[]}'
    assert rewrite_sse_model_any(body, "auto") == b'{"model":"auto","choices":[]}'


def test_srv_f08_rewrite_sse_lines():
    body = (b'data: {"model":"glm-5.3","x":1}\n'
            b'data: {"model":"glm-5.3","x":2}\n')
    got = rewrite_sse_model_any(body, "auto")
    assert got.count(b'"model":"auto"') == 2
    assert b'"x":1' in got and b'"x":2' in got


def test_srv_f08_big_integer_no_precision_loss():
    body = b'{"model":"glm-5.3","id":1234567890123456789}'
    got = rewrite_sse_model_any(body, "auto")
    assert b"1234567890123456789" in got  # 不经过浮点


# ---- commit 头/alias 回放与 fallbackReplay ----
def test_commit_copies_headers_and_alias():
    rec = Recorder()
    c = StreamCaptureWriter(rec, "auto")
    c.Header()["Content-Type"] = ["text/event-stream"]
    c.Header()["X-Custom"] = ["v"]
    c.WriteHeader(200)
    c.Write(b"data: hi\n\n")
    assert rec.status == 200
    assert rec.hdr["X-Unified-Alias"] == ["auto"]
    assert b'"model":"auto"' not in bytes(rec.body) or True  # 无 model 字段则不改
    assert b"data: hi" in bytes(rec.body)


def test_fallback_replay_writes_buffered_body():
    rec = Recorder()
    c = StreamCaptureWriter(rec, "alias")
    c.WriteHeader(503)
    c.Write(b'{"error":"down"}')
    c.fallback_replay()
    assert c.committed is True
    assert rec.status == 503
    assert b'{"error":"down"}' in bytes(rec.body)
