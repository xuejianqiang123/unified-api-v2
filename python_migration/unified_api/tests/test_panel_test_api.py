"""POST /api/panel/test 路由层测试（契约 §1.7，v1.5）：双形态、失败映射矩阵、审计。

机械纪律锚点：
- 成功**不经面板信封**（OpenAI 形顶层直出）；失败=信封 {ok:false,error:{code,message}}；
- **上游非 2xx / 不可达 / 超时一律 502 upstream_error，绝不透传上游 401/403**；
- 审计 panel.test 行六字段锁死，**绝不落 messages**（含哨兵内容机械断言）；
- 测试台请求照常落 activity.jsonl（Go 统计同源）；固定会话标识 panel-test。
"""
from __future__ import annotations

import base64
import json
import re
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import (  # noqa: E402
    failclass, prod_config, prod_dispatch, prod_gateway, relay,
)
from python_migration.unified_api.panel.audit import AuditLog  # noqa: E402
from python_migration.unified_api.panel.gate import build_panel_state  # noqa: E402
from python_migration.unified_api.panel.session import SessionStore  # noqa: E402
from python_migration.unified_api.testkit import ReadOnlyOsFS  # noqa: E402

_PW = "pw-good-123"
_MSG = [{"role": "user", "content": "SENTINEL-MSG-7c31 绝不落审计"}]

SSE_OK = (b'data: {"id":"c1","object":"chat.completion.chunk","model":"glm-5.3-real",'
          b'"choices":[{"index":0,"delta":{"content":"A"},"finish_reason":null}]}\n\n'
          b'data: {"id":"c1","object":"chat.completion.chunk","model":"glm-5.3-real",'
          b'"choices":[{"index":0,"delta":{"content":"B"},"finish_reason":"stop"}]}\n\n'
          b'data: [DONE]\n\n')

JSON_OK = (b'{"id":"c1","object":"chat.completion","model":"glm-5.3-real",'
           b'"choices":[{"index":0,"message":{"role":"assistant","content":"REAL"},'
           b'"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":2}}')

UP_401 = b'{"error":{"message":"bad key","type":"auth","code":"invalid_api_key"}}'


class FakeActivity:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def record(self, **kw) -> None:
        self.rows.append(kw)


class ReadOnlyFsMem:
    def exists(self, path): return False
    def read_bytes(self, path): return b"{}"


def _cfg():
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test-key",
        "aliases": {"glm-5.3": {"providers": ["trae"], "model": "glm-5.3-real"}},
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"}},
        "panel": {"enabled": True, "auth": "admin:" + _PW},
    }).encode()
    return prod_config.load_prod_config(raw)


def _make(tmp_path, responses=None):
    transport = relay.FakeTransport(responses or [])
    cfg = _cfg()
    client = relay.Client(
        relay.Pool(relay.Options(state_file=""), clock=FakeClock(),
                   state={"endpoints": []}), transport=transport)
    activity = FakeActivity()
    state = build_panel_state(cfg, base=tmp_path, audit=AuditLog(tmp_path / "admin_audit.log"),
                              now=lambda: 1_000_000.0,
                              store=SessionStore(now=lambda: 1_000_000.0))
    app = prod_gateway.build_prod_app(cfg, client, ReadOnlyFsMem(),
                                      trae_transport=transport, panel_state=state,
                                      activity_log=activity)
    c = TestClient(app, base_url="http://127.0.0.1:8900")
    return c, transport, activity, tmp_path


def _login(c: TestClient):
    return c.post("/api/panel/login", json={"username": "admin", "password": _PW})


def _post(c: TestClient, body):
    return c.post("/api/panel/test", json=body)


def _audit_rows(tmp_path) -> list[dict]:
    p = tmp_path / "admin_audit.log"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------- 鉴权 ----------------------------------------------------------------
def test_unauthenticated_401(tmp_path):
    c, *_ = _make(tmp_path)
    r = _post(c, {"model": "glm-5.3", "messages": _MSG})
    assert r.status_code == 401 and r.json()["error"]["code"] == "panel_unauthorized"


def test_bearer_without_cookie_not_accepted(tmp_path):
    # §1.6 互不串：/api/panel/* 只认 cookie，Bearer 不顶用。
    c, *_ = _make(tmp_path)
    r = c.post("/api/panel/test", json={"model": "glm-5.3", "messages": _MSG},
               headers={"Authorization": "Bearer sk-test-key"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "panel_unauthorized"


# ---------------------------------------------------------------- 成功双形态 ----------------------------------------------------------------
def test_success_non_stream_raw_openai_shape(tmp_path):
    c, tr, act, tp = _make(tmp_path, [relay.Response(200, JSON_OK,
                                                     {"Content-Type": ["application/json"]})])
    assert _login(c).status_code == 200
    r = _post(c, {"model": "glm-5.3", "messages": _MSG, "stream": False})
    assert r.status_code == 200
    d = r.json()
    assert "ok" not in d  # 成功不经面板信封
    assert d["choices"][0]["message"]["content"] == "REAL"
    assert d["model"] == "glm-5.3"  # 门闩上游真名回写别名
    assert act.rows and act.rows[-1]["alias"] == "glm-5.3" and act.rows[-1]["status"] == 200
    assert act.rows[-1]["failclass"] == failclass.OK and act.rows[-1]["stream"] is False


def test_success_stream_sse_frames_passthrough(tmp_path):
    c, tr, act, tp = _make(tmp_path, [relay.Response(
        200, SSE_OK, {"Content-Type": ["text/event-stream"]}, chunks=())])
    assert _login(c).status_code == 200
    r = _post(c, {"model": "glm-5.3", "messages": _MSG, "stream": True})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert '"content":"A"' in r.text and '"content":"B"' in r.text
    assert "[DONE]" in r.text and '"model":"glm-5.3"' in r.text
    assert act.rows[-1]["stream"] is True


def test_forward_passthrough_fields_and_session_id(tmp_path):
    captured: list[relay.Request] = []
    c, tr, act, tp = _make(tmp_path, [relay.Response(200, JSON_OK,
                                                     {"Content-Type": ["application/json"]})])
    tr.on_send = captured.append
    assert _login(c).status_code == 200
    body = {"model": "glm-5.3", "messages": _MSG, "stream": False,
            "temperature": 0.7, "max_tokens": 33, "foo": "bar"}
    assert _post(c, body).status_code == 200
    req = captured[-1]
    sent = json.loads(base64.b64decode(tr.calls[-1]["body_b64"]))
    assert sent["temperature"] == 0.7 and sent["max_tokens"] == 33 and sent["foo"] == "bar"
    assert sent["model"] == "glm-5.3-real"  # 顶层 model 改写为上游真名，其余原样
    # G19①/G19b（拍板⑧A=修）：X-Session-Id **不作任何出站头**——测试台 panel-test
    # 只作内部会话键入参（喂 doubao/loomy 派生，豆包路径得 "s:panel-test"，见
    # test_session_keys.py）。Chat 头族保真=Content-Type/Accept(+Authorization)。
    assert req.headers.get("X-Session-Id") is None
    assert set(req.headers) <= {"Content-Type", "Accept", "Authorization"}
    assert "Content-Type" in req.headers and "Accept" in req.headers
    assert req.budget is not None and req.budget.connect == 5.0 and req.budget.total == 120.0


def test_stream_budget_shape(tmp_path):
    captured: list[relay.Request] = []
    c, tr, act, tp = _make(tmp_path, [relay.Response(200, SSE_OK,
                                                     {"Content-Type": ["text/event-stream"]})])
    tr.on_send = captured.append
    assert _login(c).status_code == 200
    _post(c, {"model": "glm-5.3", "messages": _MSG, "stream": True})
    b = captured[-1].budget
    assert (b.connect, b.first_frame, b.idle, b.total) == (5.0, 30.0, 60.0, 300.0)


# ---------------------------------------------------------------- 失败映射矩阵 ----------------------------------------------------------------
def test_upstream_401_mapped_502_never_leaked(tmp_path):
    c, tr, act, tp = _make(tmp_path, [relay.Response(401, UP_401,
                                                     {"Content-Type": ["application/json"]})])
    assert _login(c).status_code == 200
    r = _post(c, {"model": "glm-5.3", "messages": _MSG})
    assert r.status_code == 502  # 绝不透传上游 401
    d = r.json()
    assert d["ok"] is False and d["error"]["code"] == "upstream_error"
    assert "bad key" in d["error"]["message"]  # summarize_upstream_err 同源提炼
    assert act.rows[-1]["status"] == 502


def test_upstream_500_mapped_502(tmp_path):
    c, *_ = _make(tmp_path, [relay.Response(500, b'{"error":{"message":"boom","code":"x"}}',
                                            {"Content-Type": ["application/json"]})])
    assert _login(c).status_code == 200
    r = _post(c, {"model": "glm-5.3", "messages": _MSG})
    assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_error"
    assert "boom" in r.json()["error"]["message"]


def test_upstream_unreachable_mapped_502(tmp_path):
    # FakeTransport 无预设响应即抛 RelayError → _call_provider 归一 502 unreachable。
    c, *_ = _make(tmp_path, responses=[])
    assert _login(c).status_code == 200
    r = _post(c, {"model": "glm-5.3", "messages": _MSG})
    d = r.json()
    assert r.status_code == 502 and d["error"]["code"] == "upstream_error"
    # v1.5.3 勘误 3：upstream_unreachable 仅内部分类名，信封外露恒 upstream_error；
    # message 人话文案，内部分类名绝不出现在外露 message。
    assert "upstream_unreachable" not in d["error"]["message"]
    assert "不可达" in d["error"]["message"]


def test_unknown_alias_400_invalid_request(tmp_path):
    c, tr, act, tp = _make(tmp_path)
    assert _login(c).status_code == 200
    r = _post(c, {"model": "ghost", "messages": _MSG})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
    # 裁定 1 边界：message 指名 model 字段与实际值（「哪个字段、实际什么」）。
    msg = r.json()["error"]["message"]
    assert "model" in msg and "ghost" in msg
    assert not tr.calls  # fail-closed：绝不静默发往某家
    rows = [x for x in _audit_rows(tp) if x["action"] == "panel.test"]
    assert rows[-1]["status"] == 400 and rows[-1]["target"] == "ghost"


@pytest.mark.parametrize("payload,frag", [
    ({"model": "glm-5.3"}, "messages"),
    ({"model": "glm-5.3", "messages": []}, "messages"),
    ({"model": "glm-5.3", "messages": "x"}, "messages"),
    ({"model": "glm-5.3", "messages": [1]}, "元素"),
    ({"messages": _MSG}, "model"),
    ({"model": "", "messages": _MSG}, "model"),
    ({"model": "  ", "messages": _MSG}, "model"),
    ({"model": 5, "messages": _MSG}, "model"),
    ({"model": "glm-5.3", "messages": _MSG, "stream": "true"}, "stream"),
    ({"model": "glm-5.3", "messages": _MSG, "stream": 1}, "stream"),
    ({"model": "glm-5.3", "messages": _MSG, "stream": None}, "stream"),
])
def test_validation_matrix_400(tmp_path, payload, frag):
    c, tr, act, tp = _make(tmp_path)
    assert _login(c).status_code == 200
    r = _post(c, payload)
    assert r.status_code == 400
    d = r.json()
    assert d["ok"] is False and d["error"]["code"] == "invalid_request"
    assert frag in d["error"]["message"]
    assert not tr.calls  # 校验失败绝不进转发链
    assert _audit_rows(tp)[-1]["status"] == 400  # 失败也落行


def test_non_json_and_non_object_400(tmp_path):
    c, *_ = _make(tmp_path)
    assert _login(c).status_code == 200
    r1 = c.post("/api/panel/test", content=b"not json",
                headers={"Content-Type": "application/json"})
    r2 = c.post("/api/panel/test", content=b'[]',
                headers={"Content-Type": "application/json"})
    assert r1.status_code == r2.status_code == 400
    assert "JSON 对象" in r1.json()["error"]["message"]
    assert "JSON 对象" in r2.json()["error"]["message"]


def test_body_over_1mb_400(tmp_path):
    c, tr, act, tp = _make(tmp_path)
    assert _login(c).status_code == 200
    big = {"model": "glm-5.3", "messages": _MSG,
           "pad": "x" * (1024 * 1024)}
    r = c.post("/api/panel/test", content=json.dumps(big).encode(),
               headers={"Content-Type": "application/json"})
    assert r.status_code == 400 and "1MB" in r.json()["error"]["message"]
    assert not tr.calls


def test_empty_stream_2xx_mapped_502(tmp_path):
    # 2xx 空壳（EMPTY）绝不回 200 空流：信封 502 + 可读提示。
    c, *_ = _make(tmp_path, [relay.Response(200, b"",
                                            {"Content-Type": ["text/event-stream"]})])
    assert _login(c).status_code == 200
    r = _post(c, {"model": "glm-5.3", "messages": _MSG, "stream": True})
    assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_error"


# 空流判定口径（v1.5.3 裁定 2）：整条流**无任何内容帧**（无携带
# delta.content/reasoning_content 的 data: 帧）即算空——role-only 首帧、
# 纯 [DONE]、content:"" 空转帧都算空；有任一真实内容帧则不算。
_ROLE_ONLY = (b'data: {"id":"c1","object":"chat.completion.chunk","model":"glm-5.3-real",'
              b'"choices":[{"index":0,"delta":{"role":"assistant","content":""},'
              b'"finish_reason":null}]}\n\n'
              b'data: [DONE]\n\n')
_DONE_ONLY = b"data: [DONE]\n\n"
_ROLE_THEN_CONTENT = (b'data: {"id":"c1","choices":[{"index":0,'
                      b'"delta":{"role":"assistant","content":""}}]}\n\n'
                      b'data: {"id":"c1","choices":[{"index":0,'
                      b'"delta":{"content":"hi"}}]}\n\n'
                      b'data: [DONE]\n\n')


@pytest.mark.parametrize("body", [_ROLE_ONLY, _DONE_ONLY])
def test_stream_without_content_frames_is_empty_502(tmp_path, body):
    # role-only 首帧 / 纯 [DONE] 都算空流：绝不 200 空载荷（P0-2）。
    c, *_ = _make(tmp_path, [relay.Response(200, body,
                                            {"Content-Type": ["text/event-stream"]})])
    assert _login(c).status_code == 200
    r = _post(c, {"model": "glm-5.3", "messages": _MSG, "stream": True})
    assert r.status_code == 502
    d = r.json()
    assert d["ok"] is False and d["error"]["code"] == "upstream_error"
    assert "空 SSE 流" in d["error"]["message"]


def test_stream_with_any_content_frame_not_empty(tmp_path):
    # 有任一真实内容帧即不算空流（role 帧带 content:"" 不算内容帧，后面真内容帧算）。
    c, *_ = _make(tmp_path, [relay.Response(200, _ROLE_THEN_CONTENT,
                                            {"Content-Type": ["text/event-stream"]})])
    assert _login(c).status_code == 200
    r = _post(c, {"model": "glm-5.3", "messages": _MSG, "stream": True})
    assert r.status_code == 200
    assert '"content":"hi"' in r.text


# 工具调用流：上游 200 + tool_calls 帧，delta 无 content/reasoning_content。
# 现场形状取自 2026-12-05 trae deepseek-v4.1-flash 强制工具调用实测（4 帧 / 1247B）。
_TOOL_ONLY = (b'data: {"id":"","object":"chat.completion.chunk","model":"glm-5.3-real",'
              b'"choices":[{"index":0,"delta":{"content":""},"finish_reason":null}]}\n\n'
              b'data: {"id":"c1","object":"chat.completion.chunk","model":"glm-5.3-real",'
              b'"choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}\n\n'
              b'data: {"id":"c1","object":"chat.completion.chunk","model":"glm-5.3-real",'
              b'"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_probe_1",'
              b'"type":"function","function":{"name":"get_weather","arguments":"{\\"city\\":\\"BJ\\"}"}}]},'
              b'"finish_reason":null}]}\n\n'
              b'data: {"id":"c1","object":"chat.completion.chunk","model":"glm-5.3-real",'
              b'"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}],'
              b'"usage":{"prompt_tokens":778,"completion_tokens":60,"total_tokens":838}}\n\n'
              b'data: [DONE]\n\n')
_EMPTY_TOOL_CALLS = (b'data: {"id":"c1","choices":[{"index":0,'
                     b'"delta":{"tool_calls":[]},"finish_reason":null}]}\n\n'
                     b'data: [DONE]\n\n')


def test_stream_with_tool_calls_only_not_empty(tmp_path):
    """工具调用是有效载荷：不得因 delta 无 content 而误判 502 空流。"""
    c, *_ = _make(tmp_path, [relay.Response(200, _TOOL_ONLY,
                                            {"Content-Type": ["text/event-stream"]})])
    assert _login(c).status_code == 200
    r = _post(c, {"model": "glm-5.3", "messages": _MSG, "stream": True})
    assert r.status_code == 200
    assert '"tool_calls"' in r.text and '"get_weather"' in r.text


def test_stream_with_empty_tool_calls_still_empty(tmp_path):
    """反例：空 tool_calls 数组不是有效载荷，仍判空 502。"""
    c, *_ = _make(tmp_path, [relay.Response(200, _EMPTY_TOOL_CALLS,
                                            {"Content-Type": ["text/event-stream"]})])
    assert _login(c).status_code == 200
    r = _post(c, {"model": "glm-5.3", "messages": _MSG, "stream": True})
    assert r.status_code == 502 and "空 SSE 流" in r.json()["error"]["message"]


# ---------------------------------------------------------------- 审计与流水 ----------------------------------------------------------------
def test_audit_row_shape_and_never_messages(tmp_path):
    c, tr, act, tp = _make(tmp_path, [relay.Response(200, JSON_OK,
                                                     {"Content-Type": ["application/json"]})])
    assert _login(c).status_code == 200
    r = _post(c, {"model": "glm-5.3", "messages": _MSG})
    assert r.status_code == 200
    rows = [x for x in _audit_rows(tp) if x["action"] == "panel.test"]
    assert rows, "panel.test 审计行缺失（成功也必须落行）"
    row = rows[-1]
    assert set(row) == {"ts", "action", "target", "status", "remote", "key"}  # 六字段锁死
    assert row["target"] == "glm-5.3" and row["status"] == 200
    assert re.fullmatch(r"[0-9a-f]{8}", row["key"])  # 会话指纹 8 位，非明文
    raw_line = (tp / "admin_audit.log").read_text(encoding="utf-8").splitlines()[-1]
    assert "SENTINEL-MSG-7c31" not in raw_line  # messages 哨兵绝不落审计
    assert "messages" not in raw_line


def test_activity_row_recorded_for_test_request(tmp_path):
    c, tr, act, tp = _make(tmp_path, [relay.Response(200, JSON_OK,
                                                     {"Content-Type": ["application/json"]})])
    assert _login(c).status_code == 200
    _post(c, {"model": "glm-5.3", "messages": _MSG})
    row = act.rows[-1]
    assert row["alias"] == "glm-5.3" and row["model"] == "glm-5.3-real"
    assert row["provider"] == "trae" and row["status"] == 200
    assert "messages" not in row  # 流水行不含内容字段
