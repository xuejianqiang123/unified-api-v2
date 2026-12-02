"""GET /api/panel/runtime + POST /api/panel/provider-order（契约 §1.9，v1.6）。

机械纪律锚点：
- in_flight 进程态全枚举键恒值（缺 0），归因粒度 = provider 尝试（failover 计数迁移）；
- last5m 纯日志派生：窗口含 superseded 行、ok = status ∈ [200,400)、坏行跳过；
- selection_mode 只读透传（键缺 = weighted）；provider_order 缺省序 = 首候选
  频次种子 + Go 注册 Order 补齐（G23 拍板⑨A）；GET 读启动快照内存视图
  （G23⑤：绕过面板改档须重启才生效）；
- POST：两分支并存（G25 Option A：order 键在场含空数组走 order 校验，order
  键完全缺席才走 first 短写）、空数组 400（Go 实坑）、响应展示 fillProviders
  补尾、**落盘/内存视图存提交原样**（G26 raw）、幂等重放、tmp+rename 落盘、
  审计 panel.provider_order 六字段（target：order 形 = 逗号连接提交 names /
  first 形 = first 原样）、落盘失败 500 大声报错、影子 503 writer_not_owner。
"""
from __future__ import annotations

import base64
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from python_migration.oracle.clock import FakeClock  # noqa: E402
from python_migration.unified_api import prod_config, prod_dispatch, prod_gateway, relay  # noqa: E402
from python_migration.unified_api.inflight import InFlightCounter  # noqa: E402
from python_migration.unified_api.panel import provider_order  # noqa: E402
from python_migration.unified_api.panel.audit import AuditLog  # noqa: E402
from python_migration.unified_api.panel.gate import build_panel_state  # noqa: E402
from python_migration.unified_api.panel.runtime_api import last5m_summary  # noqa: E402
from python_migration.unified_api.panel.session import SessionStore  # noqa: E402
from python_migration.unified_api.testkit import ReadOnlyOsFS  # noqa: E402

_PW = "pw-good-123"
_ENUM = ["trae", "relay", "doubao", "loomy", "codearts", "workbuddy"]  # §4.1 枚举序

# G23 缺省序断言夹具（拍板⑨A）：首候选频次种子 [doubao]（glm-5.3 首候选 doubao、
# kimi-k3 首候选 trae → 白名单过滤剩 doubao）+ Go 注册 Order（workbuddy/doubao/
# trae/loomy/codearts/relay）补尾。
_DEFAULT_ORDER = ["doubao", "workbuddy", "trae", "loomy", "codearts", "relay"]

JSON_OK = (b'{"id":"c1","object":"chat.completion","model":"glm-5.3-real",'
           b'"choices":[{"index":0,"message":{"role":"assistant","content":"REAL"},'
           b'"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":2}}')

_ALIASES = {
    "glm-5.3": {"providers": ["doubao", "workbuddy", "trae", "codearts"], "model": "glm-5.3-real"},
    "kimi-k3": {"providers": ["trae", "relay"], "model": "kimi-real"},
}


class FakeActivity:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def record(self, **kw) -> None:
        self.rows.append(kw)


class ReadOnlyFsMem:
    def exists(self, path): return False
    def read_bytes(self, path): return b"{}"


def _cfg(pool=None, aliases=None):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test-key",
        "aliases": aliases if aliases is not None else _ALIASES,
        "providers": {"trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
                      # G3 relay 分发门：failover 迁移用例需 relay 接线，在此开门
                      # （同现役 config enabled=true 口径）。
                      "relay": {"enabled": True, "state_file": ""}},
        "pool": pool if pool is not None else {"selection_mode": "priority"},
        "panel": {"enabled": True, "auth": "admin:" + _PW},
    }).encode()
    return prod_config.load_prod_config(raw)


def _make(tmp_path, *, pool=None, aliases=None, with_audit=True, counter=None):
    cfg = _cfg(pool=pool, aliases=aliases)
    transport = relay.FakeTransport([])
    client = relay.Client(
        relay.Pool(relay.Options(state_file=""), clock=FakeClock(),
                   state={"endpoints": []}), transport=transport)
    state = build_panel_state(
        cfg, base=tmp_path,
        audit=AuditLog(tmp_path / "admin_audit.log") if with_audit else None,
        now=lambda: 1_000_000.0,
        store=SessionStore(now=lambda: 1_000_000.0))
    app = prod_gateway.build_prod_app(cfg, client, ReadOnlyFsMem(),
                                      trae_transport=transport, panel_state=state,
                                      activity_log=FakeActivity(), in_flight=counter)
    return TestClient(app, base_url="http://127.0.0.1:8900"), counter


def _login(c: TestClient):
    return c.post("/api/panel/login", json={"username": "admin", "password": _PW})


def _audit_rows(tmp_path) -> list[dict]:
    p = tmp_path / "admin_audit.log"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def _order_path(tmp_path) -> Path:
    return tmp_path / "data" / "provider_order.json"


def _write_activity(tmp_path, lines: list[str]) -> None:
    d = tmp_path / "data"
    d.mkdir(parents=True, exist_ok=True)
    (d / "activity.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _row(at: datetime, *, provider: str = "trae", status: int = 200,
         superseded: bool = False) -> str:
    o = {"at": at.astimezone().isoformat(timespec="microseconds"),
         "provider": provider, "model": "m", "alias": "a", "status": status,
         "ms": 10, "stream": False, "tokens": -1}
    if superseded:
        o["superseded"] = True
    return json.dumps(o, ensure_ascii=False)


# ---------------------------------------------------------------- InFlightCounter ----------------------------------------------------------------

def test_inflight_counter_pairs_and_clamp():
    c = InFlightCounter()
    c.incr("trae")
    c.incr("trae")
    c.incr("relay")
    assert c.snapshot() == {"trae": 2, "relay": 1}
    c.decr("trae")
    c.decr("relay")
    assert c.snapshot() == {"trae": 1, "relay": 0}
    c.decr("trae")
    c.decr("ghost")  # 缺对 decr 钳 0，负数不上 UI
    assert c.snapshot() == {"trae": 0, "relay": 0, "ghost": 0}
    snap = c.snapshot()
    snap["trae"] = 99  # 快照是副本，不污染进程态
    assert c.snapshot() == {"trae": 0, "relay": 0, "ghost": 0}


class _SnapshotTransport(relay.FakeTransport):
    """send 期间抓取计数器快照（断言「在途」语义）。"""

    def __init__(self, responses, counter):
        super().__init__(responses)
        self.counter = counter
        self.seen: list[dict] = []

    def send(self, req):
        self.seen.append(self.counter.snapshot())
        return super().send(req)


class _StubRelayClient:
    """relay 分支最小桩：pool_ref=None + chat 返回成功（仅测计数迁移）。"""

    def __init__(self, counter):
        self.counter = counter
        self.seen: list[dict] = []

    def pool_ref(self):
        return None

    def chat(self, body, **kw):
        self.seen.append(self.counter.snapshot())
        return {"status": 200, "headers": {},
                "body_b64": base64.b64encode(JSON_OK).decode()}


def _dispatcher(transport, relay_client, counter):
    cfg = _cfg(aliases={"glm-5.3": {"providers": ["trae"], "model": "glm-5.3-real"}})
    return prod_dispatch.ProviderDispatcher(cfg, transport, relay_client,
                                            in_flight=counter)


def test_dispatcher_inflight_per_attempt_incr_decr():
    counter = InFlightCounter()
    tr = _SnapshotTransport([relay.Response(200, JSON_OK,
                                            {"Content-Type": ["application/json"]})], counter)
    d = _dispatcher(tr, _StubRelayClient(counter), counter)
    out = d.dispatch(b'{"model":"glm-5.3","messages":[]}', "application/json",
                     "glm-5.3", {"providers": ["trae"], "model": "glm-5.3-real"})
    assert out.status == 200
    assert tr.seen == [{"trae": 1}]  # send 期间在途=1
    assert counter.snapshot().get("trae", 0) == 0  # try/finally 归还


def test_dispatcher_inflight_decr_on_failure_and_failover_migration():
    # trae 500（可重试）→ failover relay：计数随尝试迁移，不重复计数。
    counter = InFlightCounter()
    tr = _SnapshotTransport(
        [relay.Response(500, b'{"error":"boom"}', {"Content-Type": ["application/json"]})],
        counter)
    stub = _StubRelayClient(counter)
    d = _dispatcher(tr, stub, counter)
    out = d.dispatch(b'{"model":"glm-5.3","messages":[]}', "application/json",
                     "glm-5.3", {"providers": ["trae", "relay"], "model": "glm-5.3-real"})
    assert out.status == 200
    assert tr.seen == [{"trae": 1}]
    assert stub.seen == [{"trae": 0, "relay": 1}]  # 切换后计数在 relay，trae 已归还
    assert counter.snapshot().get("relay", 0) == 0


# ---------------------------------------------------------------- last5m 派生 ----------------------------------------------------------------

def test_last5m_window_ok_superseded_and_bad_lines(tmp_path):
    now = datetime.now().astimezone()
    _write_activity(tmp_path, [
        _row(now - timedelta(seconds=30), provider="workbuddy", status=200, superseded=True),
        _row(now - timedelta(minutes=1), provider="trae", status=200),
        _row(now - timedelta(minutes=2), provider="trae", status=503),
        _row(now - timedelta(minutes=1), provider="relay", status=204),
        _row(now - timedelta(minutes=6), provider="trae", status=200),  # 窗口外
        '{"broken": ',  # 坏行跳过不炸整读
    ])
    s = last5m_summary(tmp_path / "data" / "activity.jsonl", now=now)
    assert s["requests"] == 4  # 含 superseded 行；窗口外与坏行不计
    assert s["ok"] == 3  # 200/204/200 计 ok；503 不计
    assert s["by_provider"] == {"trae": 2, "relay": 1, "doubao": 0, "loomy": 0,
                                "codearts": 0, "workbuddy": 1}


def test_last5m_missing_file_all_zero():
    s = last5m_summary(Path("no/such/activity.jsonl"))
    assert s == {"requests": 0, "ok": 0,
                 "by_provider": {p: 0 for p in _ENUM}}


# ---------------------------------------------------------------- GET /api/panel/runtime ----------------------------------------------------------------

def test_runtime_requires_auth(tmp_path):
    c, _ = _make(tmp_path)
    assert c.get("/api/panel/runtime").status_code == 401
    assert c.post("/api/panel/provider-order", json={"order": ["trae"]}).status_code == 401


def test_get_runtime_shape_and_source_config(tmp_path):
    counter = InFlightCounter()
    counter.incr("trae")
    counter.incr("trae")
    counter.incr("relay")
    now = datetime.now().astimezone()
    _write_activity(tmp_path, [_row(now - timedelta(seconds=20), provider="trae", status=200)])
    c, _ = _make(tmp_path, counter=counter)
    assert _login(c).status_code == 200
    d = c.get("/api/panel/runtime").json()["data"]
    assert d["in_flight"] == {"trae": 2, "relay": 1, "doubao": 0, "loomy": 0,
                              "codearts": 0, "workbuddy": 0}  # 全枚举键恒值（缺 0）
    assert d["last5m"]["requests"] == 1 and d["last5m"]["ok"] == 1
    assert set(d["last5m"]["by_provider"]) == set(_ENUM)
    assert d["selection_mode"] == "priority"  # config 只读透传
    # 缺省序 = 首候选频次种子 + Go 注册 Order 补齐（G23 拍板⑨A）。
    assert d["provider_order"] == {"order": _DEFAULT_ORDER, "source": "config"}


def test_selection_mode_missing_defaults_weighted(tmp_path):
    c, _ = _make(tmp_path, pool={})
    assert _login(c).status_code == 200
    d = c.get("/api/panel/runtime").json()["data"]
    assert d["selection_mode"] == "weighted"


def test_override_go_era_file_passthrough(tmp_path):
    # 现存 Go 时代档 {"order":[…]} 形状直接认作 override（全枚举无重复原样）。
    go_era = ["trae", "loomy", "codearts", "workbuddy", "doubao", "relay"]
    d_path = tmp_path / "data"
    d_path.mkdir(parents=True)
    (d_path / "provider_order.json").write_text(json.dumps({"order": go_era}), encoding="utf-8")
    c, _ = _make(tmp_path)
    assert _login(c).status_code == 200
    d = c.get("/api/panel/runtime").json()["data"]
    assert d["provider_order"] == {"order": go_era, "source": "override"}


def test_override_subset_filled_and_corrupt_degrades(tmp_path):
    d_path = tmp_path / "data"
    d_path.mkdir(parents=True)
    (d_path / "provider_order.json").write_text(json.dumps({"order": ["relay", "trae"]}),
                                                encoding="utf-8")
    c, _ = _make(tmp_path)
    assert _login(c).status_code == 200
    d = c.get("/api/panel/runtime").json()["data"]
    # fillProviders 出口补齐（Go 注册 Order 补尾）：相对序不丢。
    assert d["provider_order"] == {
        "order": ["relay", "trae", "workbuddy", "doubao", "loomy", "codearts"],
        "source": "override"}
    # G23⑤ 启动快照：绕过面板改档，旧实例显示/生效仍是启动值（无「活文件」假象）。
    (d_path / "provider_order.json").write_text("{corrupt", encoding="utf-8")
    d = c.get("/api/panel/runtime").json()["data"]
    assert d["provider_order"]["source"] == "override"  # 旧实例不受改档影响
    # 坏档降级须重建实例（启动时 fail-closed 整档拒）：source:"config" + 缺省序，
    # 不 5xx（契约降级句）。
    c2, _ = _make(tmp_path)
    assert _login(c2).status_code == 200
    d = c2.get("/api/panel/runtime").json()["data"]
    assert d["provider_order"] == {"order": _DEFAULT_ORDER, "source": "config"}


# ---------------------------------------------------------------- POST /api/panel/provider-order ----------------------------------------------------------------

def test_post_subset_fill_persist_audit(tmp_path):
    c, _ = _make(tmp_path)
    assert _login(c).status_code == 200
    r = c.post("/api/panel/provider-order", json={"order": ["relay", "trae"]})
    assert r.status_code == 200
    d = r.json()["data"]
    filled = ["relay", "trae", "workbuddy", "doubao", "loomy", "codearts"]
    assert d == {"order": filled, "source": "override", "persisted": True}
    # G26：落盘存**提交原样**（子集进档 = 子集名）；响应/GET 展示补齐序。
    assert json.loads(_order_path(tmp_path).read_text(encoding="utf-8")) == {
        "order": ["relay", "trae"]}
    rows = [x for x in _audit_rows(tmp_path) if x["action"] == "panel.provider_order"]
    assert rows and set(rows[-1]) == {"ts", "action", "target", "status", "remote", "key"}
    assert rows[-1]["target"] == "relay,trae" and rows[-1]["status"] == 200
    assert re.fullmatch(r"[0-9a-f]{8}", rows[-1]["key"])
    d = c.get("/api/panel/runtime").json()["data"]
    assert d["provider_order"] == {"order": filled, "source": "override"}


def test_post_full_order_idempotent_replay(tmp_path):
    c, _ = _make(tmp_path)
    assert _login(c).status_code == 200
    body = {"order": list(_ENUM)}
    first = c.post("/api/panel/provider-order", json=body)
    second = c.post("/api/panel/provider-order", json=body)
    assert first.status_code == second.status_code == 200
    assert first.json()["data"] == second.json()["data"]  # 幂等：同序重放同结果
    assert json.loads(_order_path(tmp_path).read_text(encoding="utf-8")) == {"order": _ENUM}


@pytest.mark.parametrize("body,frag", [
    ({"order": []}, "不能为空数组"),            # Go 实坑：空数组静默洗平拖拽结果
    ({}, "需要 first"),                        # G25：order 缺席 + first 空/缺
    ({"first": ""}, "需要 first"),
    ({"first": "   "}, "需要 first"),
    ({"first": None}, "需要 first"),
    ({"first": "ghost"}, "first 只能是"),       # G25：first 其他值
    ({"first": 123}, "first 须为字符串"),       # 非字符串 first（Go bad_json 同义拒绝）
    ({"order": "trae"}, "order 须为数组"),
    ({"order": ["trae", "trae"]}, "重复元素"),
    ({"order": ["ghost"]}, "不是已注册的 provider 名"),
    ({"order": ["Doubao"]}, "不是已注册的 provider 名"),  # G25 保真项 9：order 不 casefold
    ({"order": [1]}, "不是已注册的 provider 名"),
    ({"order": _ENUM + ["ghost"]}, "最多 6 个"),
])
def test_post_validation_matrix_400(tmp_path, body, frag):
    c, _ = _make(tmp_path)
    assert _login(c).status_code == 200
    r = c.post("/api/panel/provider-order", json=body)
    assert r.status_code == 400
    d = r.json()
    assert d["ok"] is False and d["error"]["code"] == "invalid_request"
    assert frag in d["error"]["message"]  # 逐行 frag（first 分支消息形态与 order 分支不同）
    assert not _order_path(tmp_path).exists()  # 校验失败绝不落盘
    rows = [x for x in _audit_rows(tmp_path) if x["action"] == "panel.provider_order"]
    assert rows and rows[-1]["status"] == 400  # 失败也落行（§3.4）


def test_post_first_short_form_expands_and_audits_first_verbatim(tmp_path):
    # G25 first 短写（order 键完全缺席）：ToLower+TrimSpace，该侧排第一、另一侧第二。
    c, _ = _make(tmp_path)
    assert _login(c).status_code == 200
    r = c.post("/api/panel/provider-order", json={"first": " Doubao "})
    assert r.status_code == 200
    filled = ["doubao", "workbuddy", "trae", "loomy", "codearts", "relay"]
    assert r.json()["data"] == {"order": filled, "source": "override", "persisted": True}
    # G26：档里是 first 展开后的提交原样 ["doubao","workbuddy"]。
    assert json.loads(_order_path(tmp_path).read_text(encoding="utf-8")) == {
        "order": ["doubao", "workbuddy"]}
    rows = [x for x in _audit_rows(tmp_path) if x["action"] == "panel.provider_order"]
    assert rows[-1]["target"] == " Doubao "  # first 形：first 原样
    r = c.post("/api/panel/provider-order", json={"first": "workbuddy"})
    assert r.status_code == 200
    assert r.json()["data"]["order"][0] == "workbuddy"
    assert json.loads(_order_path(tmp_path).read_text(encoding="utf-8")) == {
        "order": ["workbuddy", "doubao"]}
    rows = [x for x in _audit_rows(tmp_path) if x["action"] == "panel.provider_order"]
    assert rows[-1]["target"] == "workbuddy"


def test_post_order_in_place_ignores_first(tmp_path):
    # G25：order 非空时 first 静默忽略（Go 同款，不做互斥校验）。
    c, _ = _make(tmp_path)
    assert _login(c).status_code == 200
    r = c.post("/api/panel/provider-order", json={"order": ["trae"], "first": "doubao"})
    assert r.status_code == 200
    assert r.json()["data"]["order"] == [
        "trae", "workbuddy", "doubao", "loomy", "codearts", "relay"]
    assert json.loads(_order_path(tmp_path).read_text(encoding="utf-8")) == {
        "order": ["trae"]}  # G26：raw 进磁盘


def test_post_non_object_body_400(tmp_path):
    c, _ = _make(tmp_path)
    assert _login(c).status_code == 200
    r = c.post("/api/panel/provider-order", content=b"[1]",
               headers={"Content-Type": "application/json"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_request"
    assert "JSON 对象" in r.json()["error"]["message"]
    assert not _order_path(tmp_path).exists()


def test_post_persist_failure_500_loud(tmp_path, monkeypatch):
    def _boom(path, order):
        raise OSError("disk full")
    monkeypatch.setattr(provider_order, "save_override", _boom)
    c, _ = _make(tmp_path)
    assert _login(c).status_code == 200
    r = c.post("/api/panel/provider-order", json={"order": ["trae"]})
    assert r.status_code == 500
    d = r.json()
    assert d["ok"] is False and d["error"]["code"] == "internal_error"
    assert "落盘失败" in d["error"]["message"]  # 大声报错，不静默
    assert "persisted" not in r.text  # 绝不声称已持久化（不静默洗内存态）
    rows = [x for x in _audit_rows(tmp_path) if x["action"] == "panel.provider_order"]
    assert rows and rows[-1]["status"] == 500  # 正交上报：审计照样落行


def test_post_shadow_instance_refuses_503(tmp_path):
    # 影子只读实例（审计写者缺席 = 不持有 data/ 写盘边界）→ 单写者护栏拒绝。
    c, _ = _make(tmp_path, with_audit=False)
    assert _login(c).status_code == 200
    r = c.post("/api/panel/provider-order", json={"order": ["trae"]})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "writer_not_owner"
    assert not _order_path(tmp_path).exists()  # 影子实例绝不写 data/
