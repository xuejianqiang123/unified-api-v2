"""relay 管理端点组测试（契约 §3.2/§3.6/§9.4 判据 1a-1e + §8 内嵌坑）。

覆盖：状态响应形状与两层词汇防混、增删改落盘、审计一行一写、专属错误码、
入参校验（坑 1/3/4）。P2 扩展在 test_relay_ext.py，原子重建在 test_relay_rebuild.py。
"""
from __future__ import annotations

import json

from relay_harness import K1, K2, K3, build

from python_migration.unified_api import relay

ZERO = "0001-01-01T00:00:00Z"


# ---- GET relay/status（§3.6）----


def test_status_shape_fields_and_vocabulary(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    r = h.c.get("/api/panel/relay/status")
    assert r.status_code == 200
    data = r.json()["data"]
    assert set(data) == {"endpoints", "summary"}
    assert data["summary"] == {"endpoints": 2, "keys": 3, "healthy_keys": 1}

    ep_a = next(e for e in data["endpoints"] if e["name"] == "epA")
    assert set(ep_a) == {"name", "base_url", "model_map", "priority", "key_counts",
                         "quota_configured", "quota", "keys"}
    assert ep_a["key_counts"] == {"healthy": 1, "total": 2}
    assert ep_a["quota"] is None and ep_a["quota_configured"] is False

    by_fp = {k["fingerprint"]: k for e in data["endpoints"] for k in e["keys"]}
    k1, k2, k3 = by_fp[relay.fingerprint(K1)], by_fp[relay.fingerprint(K2)], by_fp[relay.fingerprint(K3)]
    assert set(k1) == {"fingerprint", "label", "name", "priority", "state", "enabled",
                       "cool_until", "cool_remaining_sec", "cool_kind", "consec_fails",
                       "success_count", "err_total", "last_err", "last_success", "last_used"}
    # state 三态：disabled 优先、cooling 次之、healthy 其余（§3.6 字段口径）
    assert (k1["state"], k1["enabled"]) == ("healthy", True)
    assert (k2["state"], k2["enabled"]) == ("disabled", False)
    assert k3["state"] == "cooling" and k3["cool_remaining_sec"] > 0
    # cool_until 原生透传（v1.3.1 :293）：与 relay.json 原文逐字同、零换算
    assert k1["cool_until"] == ZERO
    assert k3["cool_until"] == "2099-01-01T00:00:00+08:00"
    # label = maskKey（前3+***+后4）；运行态透传
    assert k1["label"] == relay.maskKey(K1)
    assert (k3["cool_kind"], k3["consec_fails"], k3["success_count"], k3["err_total"]) == \
           ("transient", 2, 5, 1)
    assert k1["cool_kind"] == ""           # 非冷却吐空串（:292 空串=无）
    assert k3["last_err"] == "timeout" and k3["last_used"] == "2026-11-29T11:00:00+08:00"
    # 两层词汇防混：key/endpoint 级禁 health 字段；quota_user 不进响应
    raw = r.text
    for e in data["endpoints"]:
        assert "health" not in e and "health" not in e["key_counts"]
        for k in e["keys"]:
            assert "health" not in k
    assert "quota_user" not in raw and K1 not in raw and K2 not in raw and K3 not in raw


def test_key_counts_healthy_excludes_cooling_and_disabled_tc_s2(tmp_path, monkeypatch):
    """TC-S-2 计数语义（契约 §3.6）：key_counts.healthy 只数 state=="healthy"。

    「计数互挪」（A6 复发形态：把 enabled 数当 healthy 数）必须红——冷却中
    的 key enabled=True 但 state=cooling，不计健康；停用同理。断言值取自
    §3.6 字段口径（healthy=健康态计数），不取自运行输出。
    """
    h = build(tmp_path, monkeypatch)
    data = h.c.get("/api/panel/relay/status").json()["data"]
    ep_a = next(e for e in data["endpoints"] if e["name"] == "epA")
    ep_b = next(e for e in data["endpoints"] if e["name"] == "epB")
    # epB：k3 冷却中（enabled=True 但 state=cooling）→ 健康计数必须为 0
    k3 = ep_b["keys"][0]
    assert (k3["state"], k3["enabled"]) == ("cooling", True)
    assert ep_b["key_counts"] == {"healthy": 0, "total": 1}
    # epA：k2 停用不计健康（enabled=False 与 healthy 同向，防两读同值盲区）
    assert ep_a["key_counts"] == {"healthy": 1, "total": 2}
    # 两读分离不变式：healthy 计数 == 该站 state=="healthy" 的条数（逐条重数）
    for e in (ep_a, ep_b):
        recount = sum(1 for k in e["keys"] if k["state"] == "healthy")
        assert e["key_counts"]["healthy"] == recount


# ---- 判据 1a：add 落盘正确 + 1e 审计一行 ----


def test_add_key_persists_and_audit_1a_1e(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    k4 = "sk-NEWWKEY000000004"
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "key": k4, "name": "k4", "priority": 2})
    assert r.status_code == 200
    body = r.json()["data"]
    fp4 = relay.fingerprint(k4)
    assert body == {"fingerprint": fp4, "label": relay.maskKey(k4)}
    assert k4 not in r.text  # 明文 key 不回显

    doc = h.doc()
    entry = next(k for k in doc["endpoints"][0]["keys"] if k["fingerprint"] == fp4)
    assert entry["key"] == k4                 # 明文只进 relay.json
    assert entry["name"] == "k4" and entry["priority"] == 2
    assert entry["cool_until"] == ZERO and entry.get("consec_fails", 0) == 0
    assert entry.get("success_count", 0) == 0 and entry.get("err_total", 0) == 0
    assert h.fs.stat(h.state_file).mode == 0o600   # 0600 落盘纪律
    assert not h.fs.exists(h.state_file + ".tmp")  # 无 .tmp 残留

    lines = h.audit_lines(relay_only=True)
    assert len(lines) == 1                      # 每笔写恰一行（1e）
    line = lines[0]
    assert set(line) == {"ts", "action", "target", "status", "remote", "key"}
    assert line["action"] == "relay.key.add" and line["target"] == fp4
    assert line["status"] == 200 and line["key"] == h.audit_key()
    assert k4 not in h.audit_path.read_text(encoding="utf-8")  # 审计无明文


# ---- 判据 1b：remove + 级联 + 二次删 404 ----


def test_remove_key_and_endpoint_cascade_1b(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    fp1 = relay.fingerprint(K1)
    r = h.c.post("/api/panel/relay/key/remove", json={"fingerprint": fp1})
    assert r.status_code == 200 and r.json()["data"] == {"fingerprint": fp1}
    assert all(k["fingerprint"] != fp1 for k in h.keys_of("epA"))
    r2 = h.c.post("/api/panel/relay/key/remove", json={"fingerprint": fp1})
    assert r2.status_code == 404 and r2.json()["error"]["code"] == "key_not_found"

    r3 = h.c.post("/api/panel/relay/endpoint/remove", json={"name": "epA"})
    assert r3.status_code == 200
    assert r3.json()["data"] == {"name": "epA", "removed_keys": 1}  # 连 key 整体删除、数正确
    assert all(e["name"] != "epA" for e in h.doc()["endpoints"])
    r4 = h.c.post("/api/panel/relay/endpoint/remove", json={"name": "epA"})
    assert r4.status_code == 404 and r4.json()["error"]["code"] == "endpoint_not_found"
    assert [x["action"] for x in h.audit_lines(relay_only=True)] == \
           ["relay.key.remove", "relay.key.remove", "relay.endpoint.remove", "relay.endpoint.remove"]


# ---- 判据 1c：toggle/priority 运行态保留 + 启用即清冷却 ----


def test_toggle_and_priority_preserve_runtime_1c(tmp_path, monkeypatch):
    """TC-1c-2 判读注（relay.py 实现注记口径）：启用即清冷却 + 失败计数
    （consec_fails 归零，relay.py toggle_key:924-926 既有语义，与契约 :199
    「启用即清冷却/失败计数」括注一致）；success_count/err_total/last_* 保留。
    """
    h = build(tmp_path, monkeypatch)
    fp3 = relay.fingerprint(K3)
    r = h.c.post("/api/panel/relay/key/toggle", json={"fingerprint": fp3, "disabled": True})
    assert r.status_code == 200
    assert r.json()["data"] == {"fingerprint": fp3, "disabled": True}
    k = next(k for k in h.keys_of("epB") if k["fingerprint"] == fp3)
    assert k["disabled"] is True
    assert (k["success_count"], k["err_total"], k["last_err"]) == (5, 1, "timeout")
    assert k["cool_until"] == "2099-01-01T00:00:00+08:00"  # 停用不清冷却

    r = h.c.post("/api/panel/relay/key/toggle", json={"fingerprint": fp3, "disabled": False})
    assert r.status_code == 200
    k = next(k for k in h.keys_of("epB") if k["fingerprint"] == fp3)
    assert k["disabled"] is False and k["cool_until"] == ZERO  # 启用即清冷却（现语义）
    assert k.get("consec_fails", 0) == 0
    assert (k["success_count"], k["err_total"], k["last_err"]) == (5, 1, "timeout")
    # 视图归一：启用后非冷却 → cool_kind 吐空串（raw 残留 "transient" 不外泄）
    view = {x["fingerprint"]: x for e in h.c.get("/api/panel/relay/status").json()["data"]["endpoints"]
            for x in e["keys"]}[fp3]
    assert view["cool_kind"] == "" and view["cool_until"] == ZERO
    assert view["state"] == "healthy" and view["consec_fails"] == 0

    r = h.c.post("/api/panel/relay/key/priority", json={"fingerprint": fp3, "priority": 7})
    assert r.status_code == 200
    assert r.json()["data"] == {"fingerprint": fp3, "priority": 7}
    k = next(k for k in h.keys_of("epB") if k["fingerprint"] == fp3)
    assert k["priority"] == 7
    assert (k["success_count"], k["err_total"], k["last_err"]) == (5, 1, "timeout")


# ---- 判据 1d：落盘形状 + status 与文件逐项对得上 ----


def test_file_shape_and_status_sync_1d(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    k5 = "sk-FILESHAPE0000005"
    assert h.c.post("/api/panel/relay/key/add",
                    json={"endpoint": "epB", "key": k5}).status_code == 200
    raw = h.fs.read_bytes(h.state_file)
    assert b'\n  "endpoints"' in raw            # indent=2（_state_to_go_obj 口径）
    assert b'"fingerprint"' in raw and b'"cool_until"' in raw

    data = h.c.get("/api/panel/relay/status").json()["data"]
    status_keys = {k["fingerprint"]: k for e in data["endpoints"] for k in e["keys"]}
    for e in h.doc()["endpoints"]:
        for k in e["keys"]:
            v = status_keys[k["fingerprint"]]
            assert v["priority"] == k.get("priority", 0)
            assert v["enabled"] == (not k.get("disabled", False))
    assert data["summary"]["keys"] == 4


# ---- 站点 CRUD 形状与审计 target 口径（三处裁定 + Go 时代 target）----


def test_endpoint_crud_shapes_and_audit_targets(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    r = h.c.post("/api/panel/relay/endpoint/add",
                 json={"name": "epC", "base_url": "https://c.example.com/v1"})
    assert r.status_code == 200 and r.json()["data"] == {"name": "epC", "key_count": 0}

    r = h.c.post("/api/panel/relay/endpoint/update",
                 json={"name": "epA", "new_name": "epA2", "base_url": "https://a2.example.com"})
    assert r.status_code == 200 and r.json()["data"] == {"name": "epA2"}
    assert len(h.keys_of("epA2")) == 2          # 改名保留全部 key

    r = h.c.post("/api/panel/relay/endpoint/update",
                 json={"name": "epA2", "base_url": "https://a3.example.com"})
    assert r.json()["data"] == {"name": "epA2"}  # 无 new_name 不改名

    targets = [(x["action"], x["target"]) for x in h.audit_lines(relay_only=True)]
    assert targets == [("relay.endpoint.add", "epC"),
                       ("relay.endpoint.update", "epA->epA2"),
                       ("relay.endpoint.update", "epA2->epA2")]


# ---- 409/404 专属错误码 ----


def test_conflict_and_not_found_codes(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    r = h.c.post("/api/panel/relay/key/add", json={"endpoint": "epA", "key": K1})
    assert r.status_code == 409 and r.json()["error"]["code"] == "key_exists"
    r = h.c.post("/api/panel/relay/key/add", json={"endpoint": "epZ", "key": "sk-X" * 4})
    assert r.status_code == 404 and r.json()["error"]["code"] == "endpoint_not_found"
    r = h.c.post("/api/panel/relay/endpoint/add",
                 json={"name": "epA", "base_url": "https://x.example.com"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "endpoint_exists"
    r = h.c.post("/api/panel/relay/endpoint/update",
                 json={"name": "epA", "new_name": "epB", "base_url": "https://x.example.com"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "endpoint_exists"
    r = h.c.post("/api/panel/relay/endpoint/update",
                 json={"name": "epZ", "base_url": "https://x.example.com"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "endpoint_not_found"


# ---- 入参校验 400（坑 1/3/4 + §3.5 边界）----


def test_invalid_inputs_are_400_with_field(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    cases = [
        ({"endpoint": "epA", "key": "  "}, "key"),
        ({"endpoint": "epA", "key": "k" * 513}, "key"),
        ({"endpoint": "epA", "key": K1, "name": "n" * 65}, "name"),
        ({"endpoint": "epA", "key": K1, "priority": -1}, "priority"),
        ({"endpoint": "epA", "key": K1, "priority": True}, "priority"),
    ]
    for payload, field in cases:
        r = h.c.post("/api/panel/relay/key/add", json=payload)
        assert r.status_code == 400, payload
        assert r.json()["error"]["code"] == "invalid_request"
        assert field in r.json()["error"]["message"]

    r = h.c.post("/api/panel/relay/key/toggle",
                 json={"fingerprint": relay.fingerprint(K1), "disabled": 1})
    assert r.status_code == 400 and "disabled" in r.json()["error"]["message"]  # 坑 1 严格 bool
    r = h.c.post("/api/panel/relay/endpoint/reorder", json={"names": []})
    assert r.status_code == 400 and "names" in r.json()["error"]["message"]     # 坑 3
    r = h.c.post("/api/panel/relay/endpoint/add",
                 json={"name": "epZ", "base_url": "ftp://x"})
    assert r.status_code == 400 and "base_url" in r.json()["error"]["message"]
    r = h.c.post("/api/panel/relay/key/remove", json={"fingerprint": "zz"})
    assert r.status_code == 400 and "fingerprint" in r.json()["error"]["message"]
    r = h.c.post("/api/panel/relay/key/add", content="not-json",
                 headers={"Content-Type": "application/json"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"

