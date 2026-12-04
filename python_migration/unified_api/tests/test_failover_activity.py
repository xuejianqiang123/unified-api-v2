"""failover 被切换尝试流水生产者：端到端链路测试（Spec §4/§6）。

这是 E2/A-01 缺陷的**可证伪**回归：写者（test_activity_log.py）与读方
（test_requests_reader.py）各自单测全绿，唯独「dispatch 失败尝试 → 落
superseded 行」这段跨模块编排无人覆盖，才让缺陷在 1110 全绿下长期存活。

本文件从 dispatch(failover) → chain_execute → make_recorder.rec →
ActivityLog.record 端到端断言：
- trae403(AUTH,可切) → loomy200：两行，切走者 superseded:true、胜出者不带；
- 严格布尔契约（§3.3.1）：rows[0]["superseded"] is True（不是 "true"/1）、
  isinstance bool，且读方 read_rows 不把该行判坏行；
- 单候选仍 1 行、胜出者不双计、未接线跳过、无号 503 补写、全败行数守恒、
  写者异常不穿透、unknown_model 不写。

类型契约的双保险（test_superseded_bool_contract_* 两条）：
- 写者层 build_line 把任意 truthy superseded 写死为 JSON true（值取字面 True 而非
  入参），故生产端即便误传 "true"/1 也不可能落非布尔——契约不可能从写者突破；
- 读方层 requests_reader.read_rows 对任何非布尔 superseded（"true"/"false"/1）
  判坏行——契约不可能从消费端蒙混。
注：Spec §6.1 字面写「生产端改传 "true" 会让 is True + 坏行计数变红」，但实测
build_line:68-69 写死 True 会把字符串归一成 true，该变异不会红（保护其实更强）。
真正能证伪的是上面两条：绕过写者塞非布尔行才触发读方坏行判定。

变异反证（QA 手工）：
- 删 chat_core.rec() 里的 record_superseded_attempts 调用 → 核心用例 2 行变 1 行红；
- 去掉生产者的 provider==winner 跳过 → winner 多出 superseded 行红；
- 把 build_line 的 ("superseded", True) 改成 ("superseded", superseded) 且生产端传
  "true" → 坏行计数与 is True 断言红（证明写者归一 + 读方拒非布尔双保险）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from python_migration.unified_api import (  # noqa: E402
    chat_core, failclass, loomy_client, prod_config, prod_dispatch, relay,
)
from python_migration.unified_api.activity_log import ActivityLog, build_line  # noqa: E402
from python_migration.unified_api.panel.requests_reader import read_rows  # noqa: E402

_TR = {"Content-Type": ["application/json"]}
_TRAE_403 = b'{"error":{"code":"invalid_api_key"}}'
_JSON_500 = b'{"error":{"code":"upstream_error"}}'
_JSON_OK = (b'{"id":"c1","object":"chat.completion","model":"kimi-real",'
            b'"choices":[{"index":0,"message":{"role":"assistant","content":"REAL"},'
            b'"finish_reason":"stop"}],"usage":{"total_tokens":12}}')
_RAW = b'{"model":"kimi-k3","messages":[{"role":"user","content":"hi"}]}'


def _cfg(aliases, *, relay_enabled=True):
    raw = json.dumps({
        "listen": "127.0.0.1:8900", "api_key": "sk-test-key",
        "aliases": aliases,
        "providers": {
            "trae": {"enabled": True, "base_url": "http://127.0.0.1:8000"},
            "relay": {"enabled": relay_enabled, "state_file": ""},
        },
        "pool": {"selection_mode": "priority"},
    }).encode()
    return prod_config.load_prod_config(raw)


class _StubRelay:
    """relay 号池桩：健康账号充足（不被 _relay_unhealthy 过滤），pool_ref 供 _rec_account。"""

    def __init__(self, healthy: int = 5) -> None:
        self.healthy = healthy

    def pool_ref(self):
        return self

    def health(self):
        return (self.healthy, 10)


def _loomy_loader():
    return {"cookie": "loomy_web_session=abc", "name": "local"}


def _read_lines(path: Path):
    raw = path.read_bytes()
    assert b"\r" not in raw and raw.endswith(b"\n")
    return [json.loads(x) for x in raw.decode("utf-8").splitlines()]


def _chain(tmp_path, aliases, *, trae_resps, loomy_resps=None, alias="kimi-k3",
           relay_enabled=True, selector=None, activity=None):
    """构造真实 dispatcher + chain_execute，返回 (result, rows, path)。

    trae_resps / loomy_resps 为 relay.Response 列表；activity 可注入桩（写者失败用例）。
    """
    path = tmp_path / "activity.jsonl"
    act = activity if activity is not None else ActivityLog(path)
    tr = relay.FakeTransport(trae_resps)
    stub = _StubRelay()
    loomy_tr = relay.FakeTransport(loomy_resps) if loomy_resps is not None else None
    kw = {}
    if loomy_tr is not None:
        kw["loomy_client"] = loomy_client.LoomyClient(loomy_tr)
        kw["loomy_loader"] = _loomy_loader
    if selector is not None:
        kw["selector"] = selector
    d = prod_dispatch.ProviderDispatcher(_cfg(aliases, relay_enabled=relay_enabled),
                                         tr, stub, **kw)
    result = chat_core.chain_execute(d, stub, act, _RAW, "application/json", alias, False)
    result.record(result.status)  # 调用方在每个退出点用最终状态落行
    rows = _read_lines(path) if path.exists() else []
    return result, rows, path


def _failover_aliases():
    return {"kimi-k3": {"providers": ["trae", "loomy"], "model": "kimi-real"}}


# ---------------------------------------------------------------- 核心：两行 + 严格布尔 ----------------------------------------------------------------
def test_failover_writes_superseded_line(tmp_path):
    """trae403 → loomy200：两行；被切者 superseded:true（严格布尔）、胜出者不带。"""
    result, rows, path = _chain(
        tmp_path, _failover_aliases(),
        trae_resps=[relay.Response(403, _TRAE_403, _TR)],
        loomy_resps=[relay.Response(200, _JSON_OK, _TR)])
    assert result.kind == "success" and result.status == 200  # failover 真成功

    assert len(rows) == 2  # 关键：两行，不是旧行为的一行
    assert rows[0]["provider"] == "trae"
    assert rows[0]["status"] == 403
    assert rows[0]["superseded"] is True  # is 不用 ==（1/"true" 会漏判）
    assert isinstance(rows[0]["superseded"], bool)  # 严格布尔：字符串/整数都不合格
    assert rows[0]["failclass"] == "auth"
    assert rows[0]["tokens"] == -1
    assert rows[1]["provider"] == "loomy"
    assert rows[1]["status"] == 200
    assert rows[1].get("superseded") is not True

    # 消费端契约：superseded 行经读方 read_rows 不得判坏行（类型契约被机械守住）
    parsed, bad = read_rows(path)
    assert bad == 0 and len(parsed) == 2
    assert parsed[0].obj["superseded"] is True


# ---------------------------------------------------------------- 配套：防回归 / 防双计 / 边界 ----------------------------------------------------------------
def test_single_candidate_success_still_one_line(tmp_path):
    """单候选 200 → 1 行、无 superseded（守住旧 len(rows)==1 断言）。"""
    aliases = {"kimi-k3": {"providers": ["trae"], "model": "kimi-real"}}
    _, rows, _ = _chain(
        tmp_path, aliases,
        trae_resps=[relay.Response(200, _JSON_OK, _TR)])
    assert len(rows) == 1
    assert rows[0]["provider"] == "trae" and rows[0]["status"] == 200
    assert "superseded" not in rows[0]


def test_no_double_count_winner_not_marked(tmp_path):
    """胜出者不得有 superseded 行；总行数 = 尝试数（2 尝试 → 2 行）。"""
    _, rows, _ = _chain(
        tmp_path, _failover_aliases(),
        trae_resps=[relay.Response(403, _TRAE_403, _TR)],
        loomy_resps=[relay.Response(200, _JSON_OK, _TR)])
    marked = [r for r in rows if r.get("superseded") is True]
    assert len(marked) == 1 and marked[0]["provider"] == "trae"
    winner = [r for r in rows if r["provider"] == "loomy"]
    assert len(winner) == 1 and "superseded" not in winner[0]
    assert len(rows) == 2


def test_unwired_attempt_skipped(tmp_path):
    """候选含未接线 provider（relay disabled → wired=False）→ 不为其写行。"""
    aliases = {"kimi-k3": {"providers": ["relay", "trae", "loomy"], "model": "kimi-real"}}
    _, rows, _ = _chain(
        tmp_path, aliases, relay_enabled=False,
        trae_resps=[relay.Response(403, _TRAE_403, _TR)],
        loomy_resps=[relay.Response(200, _JSON_OK, _TR)])
    assert [r["provider"] for r in rows] == ["trae", "loomy"]
    assert all("relay" != r["provider"] for r in rows)
    assert rows[0]["superseded"] is True


def test_no_account_503_written_as_superseded(tmp_path):
    """workbuddy 无号 503 尝试（reason=no_account）写 superseded 行。"""
    aliases = {"kimi-k3": {"providers": ["workbuddy", "loomy"], "model": "kimi-real"}}
    _, rows, _ = _chain(
        tmp_path, aliases,
        selector=lambda *a, **k: None,  # 无号 → 503 attempt
        trae_resps=[],
        loomy_resps=[relay.Response(200, _JSON_OK, _TR)])
    assert len(rows) == 2
    wb = [r for r in rows if r["provider"] == "workbuddy"]
    assert len(wb) == 1
    assert wb[0]["status"] == 503 and wb[0]["superseded"] is True
    assert wb[0]["failclass"] == failclass.TRANSIENT
    assert [r for r in rows if r["provider"] == "loomy"][0].get("superseded") is not True


def test_full_failover_all_fail(tmp_path):
    """全败：最后一个 outcome.provider 写正常行，其余写 superseded，行数守恒。"""
    _, rows, _ = _chain(
        tmp_path, _failover_aliases(),
        trae_resps=[relay.Response(403, _TRAE_403, _TR)],
        loomy_resps=[relay.Response(500, _JSON_500, _TR)])
    assert len(rows) == 2  # 2 尝试 → 2 行
    assert rows[0]["provider"] == "trae" and rows[0]["superseded"] is True
    assert rows[1]["provider"] == "loomy" and rows[1]["status"] == 500
    assert "superseded" not in rows[1]


def test_writer_failure_never_breaks_response(tmp_path):
    """注入抛异常的写者：superseded 行 + 正常行都吞异常，响应仍完好。"""
    class Broken:
        def record(self, **kw):
            raise RuntimeError("disk on fire")

    result, _, _ = _chain(
        tmp_path, _failover_aliases(), activity=Broken(),
        trae_resps=[relay.Response(403, _TRAE_403, _TR)],
        loomy_resps=[relay.Response(200, _JSON_OK, _TR)])
    assert result.kind == "success" and result.status == 200


def test_unknown_model_no_superseded(tmp_path):
    """unknown_model（outcome=None）→ 只写 1 行 provider 空，不写 superseded。"""
    _, rows, _ = _chain(
        tmp_path, {}, alias="not-registered",
        trae_resps=[], loomy_resps=None)
    assert len(rows) == 1
    assert rows[0]["provider"] == "" and "superseded" not in rows[0]


# ---------------------------------------------------------------- §3.3.1 严格布尔契约：双保险 ----------------------------------------------------------------
def test_superseded_bool_contract_writer_normalizes_any_truthy():
    """写者层：build_line 把任意 truthy superseded 写死为 JSON true（非传入值）。

    这解释了为何「生产端改传 'true'」的变异不会红：write 侧已不可能落非布尔。
    锁死此性质——若有人把 build_line 改成 (superseded, superseded) 原样写出，
    本测试立即变红。
    """
    for truthy in (True, "true", "false", 1, "yes"):
        line = build_line(at="a", provider="p", model="m", alias="x", account="",
                          status=403, ms=1, stream=False, superseded=truthy)
        val = json.loads(line)["superseded"]
        assert val is True and isinstance(val, bool), (truthy, val)
    # falsy → 省略键（omitempty 语义）
    line = build_line(at="a", provider="p", model="m", alias="x", account="",
                      status=200, ms=1, stream=False, superseded="")
    assert "superseded" not in json.loads(line)


def test_superseded_bool_contract_reader_rejects_non_bool(tmp_path):
    """读方层：绕过写者塞入非布尔 superseded 行，read_rows 整行判坏行丢弃。

    模拟"若某处自拼 JSON 写出 'superseded':'true' 字符串"，验证消费端防线有效
    （面板 truthy 误显徽章 + 读方整行丢弃的双重风险由这层拦下）。
    """
    good = {"at": "2026-11-30T10:00:00+08:00", "provider": "trae", "model": "m",
            "alias": "x", "status": 403, "ms": 1, "stream": False, "tokens": -1}
    lines = []
    for bad_val in ("true", "false", 1, 0):
        lines.append(json.dumps({**good, "superseded": bad_val}))
    path = tmp_path / "activity.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rows, bad = read_rows(path)
    assert bad == 4 and len(rows) == 0  # 非布尔整行丢弃
    # 对照：布尔 true 行照读
    path.write_text(json.dumps({**good, "superseded": True}) + "\n", encoding="utf-8")
    rows, bad = read_rows(path)
    assert bad == 0 and len(rows) == 1 and rows[0].obj["superseded"] is True
