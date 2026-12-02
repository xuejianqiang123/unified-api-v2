"""请求流水写者测试（面板 M3 前置）：行格式契约 + 热路径零风险 + 激活语义。

畏惧缺陷（变异定向）：
- 字段序/转义漂移 → build_line 逐字节锁死；
- 写者异常穿透到响应 → 注入抛异常写者，响应必须完好；
- 并发 append 交错出坏行 → 真并发（Barrier + 线程池）逐行校验；
- 隐私泄露（api_key/prompt 入行）→ 键集白名单断言；
- 影子（只读）模式落盘 → 注入位断言（prod=False 必须 None）。
"""
import json
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import (  # noqa: E402
    prod_config, prod_gateway, prod_server, relay, shadow_auth,
)
from python_migration.unified_api.activity_log import ActivityLog, build_line  # noqa: E402
from python_migration.unified_api.testkit import ReadOnlyOsFS  # noqa: E402

TEST_KEY = "sk-prod-selftest-4c1d9e2a7b"
UP_KEY = "sk-upstream-fake-01"

_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?[+-]\d{2}:\d{2}$")


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch):
    monkeypatch.setattr(shadow_auth, "load_api_key", lambda: TEST_KEY)


def _cfg(aliases=None):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": TEST_KEY,
        "aliases": aliases or {"glm-5.3": {"providers": ["trae"], "model": "glm-5.3-upstream"}},
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
                      "relay": {"enabled": True, "state_file": "./data/relay.json",
                                "selection_mode": "round_robin"}},
        # G12 验收双跑判据组合（同 test_prod_gateway）：修复前启动即崩。
        "pool": {"selection_mode": "priority"},
        "session_sticky": {"enabled": False},
    }).encode()
    return prod_config.load_prod_config(raw)


class ReadOnlyFsMem:
    def exists(self, path): return False
    def read_bytes(self, path): return b"{}"


def _pool():
    st = {"endpoints": [{
        "name": "up", "base_url": "https://up.example.com/v1", "model_map": {},
        "keys": [{"fingerprint": relay.fingerprint(UP_KEY), "key": UP_KEY,
                  "cool_until": "", "consec_fails": 0}],
    }]}
    return relay.Pool(relay.Options(state_file=""), clock=FakeClock(),
                      fs=ReadOnlyFsMem(), state=st)


def _app(transport, activity=None, cfg=None):
    client = relay.Client(_pool(), transport=transport)
    return prod_gateway.build_prod_app(cfg or _cfg(), client, ReadOnlyFsMem(),
                                       trae_transport=transport, activity_log=activity)


def _client(app):
    return TestClient(app, headers={"Authorization": "Bearer " + TEST_KEY})


def _msg(model="glm-5.3", stream=False):
    return {"model": model, "stream": stream,
            "messages": [{"role": "user", "content": "hi"}]}


def _read_lines(path):
    raw = Path(path).read_bytes()
    assert b"\r" not in raw, "activity.jsonl 必须 LF 行尾（对齐 Go 时代文件）"
    assert raw.endswith(b"\n")
    return [json.loads(x) for x in raw.decode("utf-8").splitlines()]


JSON_OK = b'{"id":"c1","object":"chat.completion","model":"glm-5.3-upstream","choices":[{"index":0,"message":{"role":"assistant","content":"REAL"},"finish_reason":"stop"}],"usage":{"total_tokens":12}}'


# ---------------------------------------------------------------- 行格式契约（逐字节） ----------------------------------------------------------------
def test_build_line_format_parity_with_go_file():
    """现文件字段序/紧凑分隔符/转义逐字节锁死：改格式必须让本测试红。"""
    line = build_line(at="2026-11-29T14:55:17.6747885+08:00", provider="trae",
                      model="glm-5.3", alias="glm-5.3", account="2091742335607939",
                      status=200, ms=4325, stream=True, tokens=-1, failclass="ok")
    # 拍板④A（G7 v1.2）：chars 恒写、挨 tokens（本调用未传 → 0）；key 空省略、非空挨 account。
    assert line == (b'{"at":"2026-11-29T14:55:17.6747885+08:00","provider":"trae",'
                    b'"model":"glm-5.3","alias":"glm-5.3","account":"2091742335607939",'
                    b'"status":200,"ms":4325,"stream":true,"tokens":-1,"chars":0,"failclass":"ok"}')


def test_build_line_account_omitted_superseded_only_true():
    """account 空省略键（现文件 61 行即无 account）；superseded 仅 true 出现。"""
    line = build_line(at="2026-11-29T01:27:35.7751269+08:00", provider="relay",
                      model="deepseek-v4-flash", alias="deepseek-v4-flash", account="",
                      status=503, ms=28, stream=True, tokens=-1,
                      failclass="transient", superseded=True)
    rec = json.loads(line)
    # 拍板④A（G7 v1.2）：chars 恒写、挨 tokens（在 superseded 前）；key 空省略（本调用无 key）。
    assert list(rec.keys()) == ["at", "provider", "model", "alias", "status", "ms",
                                "stream", "tokens", "chars", "superseded", "failclass"]
    assert rec["superseded"] is True and "account" not in rec
    plain = build_line(at="a", provider="p", model="m", alias="al", account="",
                       status=200, ms=1, stream=False)
    assert "superseded" not in json.loads(plain)


# ---------------------------------------------------------------- 成功 / 失败落行 ----------------------------------------------------------------
def test_success_line_recorded_with_upstream_model(tmp_path):
    """成功请求落一行：model=上游真名、alias=请求别名，隐私白名单、LF 行尾。"""
    path = tmp_path / "activity.jsonl"
    t = relay.FakeTransport(relay.Response(200, JSON_OK, {"Content-Type": ["application/json"]}))
    r = _client(_app(t, ActivityLog(path))).post("/v1/chat/completions", json=_msg())
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "REAL"
    rows = _read_lines(path)
    assert len(rows) == 1
    rec = rows[0]
    # 拍板④A（G7 v1.2）：key=密钥指纹（sha256[:16]，本例无 account 故挨 alias）；chars 恒写、挨 tokens。
    assert list(rec.keys()) == ["at", "provider", "model", "alias", "key",
                                "status", "ms", "stream", "tokens", "chars", "failclass"]
    assert "account" not in rec  # 无归属标识省略键（对齐现文件 superseded 行缺省形态）
    assert rec["provider"] == "trae" and rec["alias"] == "glm-5.3"
    assert rec["model"] == "glm-5.3-upstream"       # 上游真名，非别名
    assert rec["status"] == 200 and rec["failclass"] == "ok"
    assert rec["stream"] is False and rec["tokens"] == -1
    assert isinstance(rec["ms"], int) and rec["ms"] >= 0
    assert _AT_RE.match(rec["at"])
    raw = path.read_bytes().decode("utf-8")
    assert '"hi"' not in raw and TEST_KEY not in raw and "messages" not in raw  # 不落 prompt/key


def test_account_recorded_from_x_trae_account(tmp_path):
    """有 X-Trae-Account 归属标识时 account 入行（对齐现文件 account 字段粒度）。"""
    path = tmp_path / "activity.jsonl"
    t = relay.FakeTransport(relay.Response(
        200, JSON_OK, {"Content-Type": ["application/json"], "X-Trae-Account": ["2091742335607939"]}))
    r = _client(_app(t, ActivityLog(path))).post("/v1/chat/completions", json=_msg())
    assert r.status_code == 200
    rec = _read_lines(path)[0]
    # 拍板④A（G7 v1.2）：key=密钥指纹、挨 account；chars 恒写、挨 tokens。
    assert list(rec.keys()) == ["at", "provider", "model", "alias", "account", "key",
                                "status", "ms", "stream", "tokens", "chars", "failclass"]
    assert rec["account"] == "2091742335607939"


def test_relay_line_account_uses_masked_pool_label(tmp_path):
    """relay 行 account = 端点名 / 掩码 key（对齐现文件 '棱镜API / sk-***2048' 形态）。"""
    path = tmp_path / "activity.jsonl"
    aliases = {"glm-5.3": {"providers": ["relay"], "model": "deepseek-v4-flash"}}
    t = relay.FakeTransport(relay.Response(200, JSON_OK, {"Content-Type": ["application/json"]}))
    r = _client(_app(t, ActivityLog(path), _cfg(aliases))).post("/v1/chat/completions", json=_msg())
    assert r.status_code == 200 and r.headers["X-S4-Provider"] == "relay"
    rec = _read_lines(path)[0]
    assert rec["account"] == "up / " + relay.maskKey(UP_KEY)
    assert rec["model"] == "deepseek-v4-flash" and UP_KEY not in rec["account"]  # 掩码不泄 key


def test_failure_line_records_status_and_failclass(tmp_path):
    """上游失败落一行：真实 status + failclass 分类（成功失败都记）。"""
    path = tmp_path / "activity.jsonl"
    t = relay.FakeTransport(relay.Response(
        429, b'{"error":{"code":"rate_limit_exceeded"}}', {"Content-Type": ["application/json"]}))
    r = _client(_app(t, ActivityLog(path))).post(
        "/v1/chat/completions", json=_msg(stream=True))
    assert r.status_code == 429
    rec = _read_lines(path)[0]
    assert rec["status"] == 429 and rec["failclass"] == "rate_limit"
    assert rec["provider"] == "trae" and rec["stream"] is True


def test_unknown_model_also_recorded(tmp_path):
    """未注册别名 400 也是一次请求：落行，failclass=bad_request、provider 空。"""
    path = tmp_path / "activity.jsonl"
    r = _client(_app(relay.FakeTransport(), ActivityLog(path))).post(
        "/v1/chat/completions", json=_msg(model="no-such-alias"))
    assert r.status_code == 400
    rec = _read_lines(path)[0]
    assert rec["status"] == 400 and rec["failclass"] == "bad_request"
    assert rec["provider"] == "" and rec["alias"] == "no-such-alias"
    assert "account" not in rec


# ---------------------------------------------------------------- 热路径零风险 ----------------------------------------------------------------
def test_writer_exception_never_affects_response(tmp_path):
    """写者 record 抛异常：响应必须完好如无写者（挂载点 try/except 兜底）。"""

    class Broken:
        def record(self, **kw):
            raise RuntimeError("disk on fire")

    path = tmp_path / "activity.jsonl"
    t = relay.FakeTransport(relay.Response(200, JSON_OK, {"Content-Type": ["application/json"]}))
    r = _client(_app(t, Broken())).post("/v1/chat/completions", json=_msg())
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "REAL"
    assert not path.exists()  # 写者坏了也不留半行


def test_no_writer_means_no_disk_touch(tmp_path):
    """注入 None（影子只读语义）：请求正常，零落盘。"""
    t = relay.FakeTransport(relay.Response(200, JSON_OK, {"Content-Type": ["application/json"]}))
    r = _client(_app(t)).post("/v1/chat/completions", json=_msg())
    assert r.status_code == 200
    assert list(tmp_path.iterdir()) == []


def test_record_never_raises_on_unwritable_path(tmp_path):
    """写失败只丢行 + 计数，绝不向调用方抛（record 公共接口单一失败表示）。"""
    log = ActivityLog(tmp_path / "no-such-dir" / "activity.jsonl")
    assert log.record(provider="trae", model="m", alias="a", status=200,
                      ms=1, stream=False, failclass="ok") is False
    assert log.dropped == 1


def test_concurrent_appends_produce_no_bad_lines(tmp_path):
    """真并发 append：行数不丢、逐行合法 JSON、无交错坏行。"""
    path = tmp_path / "activity.jsonl"
    log = ActivityLog(path)
    n_threads, n_each = 16, 32
    barrier = threading.Barrier(n_threads)

    def worker(i: int) -> None:
        barrier.wait()  # 对齐起跑，最大化交错压力
        for j in range(n_each):
            assert log.record(provider="trae", model="m", alias="t%d-%d" % (i, j),
                              account="", status=200, ms=j, stream=False, failclass="ok")

    with ThreadPoolExecutor(max_workers=n_threads) as pool:
        for fut in [pool.submit(worker, i) for i in range(n_threads)]:
            fut.result()  # 线程内断言失败在此上抛
    rows = _read_lines(path)
    assert len(rows) == n_threads * n_each
    assert {r["alias"] for r in rows} == {"t%d-%d" % (i, j)
                                         for i in range(n_threads) for j in range(n_each)}
    assert all(r["failclass"] == "ok" for r in rows)


# ---------------------------------------------------------------- 激活语义（影子不落盘） ----------------------------------------------------------------
def test_writer_injected_only_in_prod_mode(monkeypatch):
    """prod=False（影子只读）注入 None；prod=True（双开关 GO）才注入写者。"""
    captured = []
    orig = prod_gateway.build_prod_app

    def spy(*a, **kw):
        captured.append(kw.get("activity_log", "MISSING"))
        return orig(*a, **kw)

    monkeypatch.setattr(prod_server.prod_gateway, "build_prod_app", spy)
    prod_server.build_app_from_disk(prod=False)
    assert captured[-1] is None
    prod_server.build_app_from_disk(prod=True)
    assert isinstance(captured[-1], ActivityLog)
