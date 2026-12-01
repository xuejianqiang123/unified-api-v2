"""key「改」= 原子重建测试（契约 §3.2:208-225 v1.3.1 A 案，TC-R-1..8 / TC-K-1..5）。

判读口径（本文件锁定、QA 对照用）：
- 审计两笔不变式（:213/TC-R-5）：原子重建一次调用恰两行 relay.key.remove +
  relay.key.add（remove 行=旧指纹、add 行=新指纹），失败也落行、行状态=调用
  HTTP 状态（§3.4:249 失败也落行 + TC-1e-1 v1.3.1 判读注「一次调用=2 个写
  事件 2 行，按写事件计」——无失败例外，统一两行）。
- 列表位置（:214/TC-R-8）：原子重建原位替换（「不重排」最强式：缺省沿用旧
  priority、位置保留）；「原位置不保留」只属分步两连调（:214「才」字句）。
"""
from __future__ import annotations

from relay_harness import K1, K2, K3, build

from python_migration.unified_api import relay

ZERO = "0001-01-01T00:00:00Z"
FP1 = relay.fingerprint(K1)
FP3 = relay.fingerprint(K3)
KNEW = "sk-REPLACED000000001"


def _view(h, fp):
    vs = {x["fingerprint"]: x for e in h.c.get("/api/panel/relay/status").json()["data"]["endpoints"]
          for x in e["keys"]}
    return vs[fp]


# ---- TC-R-1 / TC-R-3 / TC-R-4：响应形状 + 分支决策表 + 缺省解析 ----


def test_rebuild_pure_rename_fp_unchanged_and_response_shape(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "name": "renamed", "replaces_fingerprint": FP1})
    assert r.status_code == 200
    # TC-R-1：带 replaces_fingerprint 时 replaces 恒给=旧指纹；不回显明文
    assert r.json()["data"] == {"fingerprint": FP1, "label": relay.maskKey(K1),
                                "replaces": FP1}
    assert K1 not in r.text
    entry = next(k for k in h.keys_of("epA") if k["fingerprint"] == FP1)
    assert entry["key"] == K1                      # 纯重建指纹不变（sha256(key) 不变式）
    assert entry["name"] == "renamed"              # 显式 name 覆盖


def test_rebuild_replace_value_new_fp_and_defaults(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    # 先造一个带 name/priority 的条目用于缺省解析逐格断言（TC-R-4）
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "key": KNEW, "name": "orig", "priority": 3})
    assert r.status_code == 200
    fp_old = relay.fingerprint(KNEW)

    # 换值：key 非空 + 替换 = 原子替换，指纹变（TC-R-3/TC-K-1）
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "key": K1 + "X", "replaces_fingerprint": fp_old})
    assert r.status_code == 200
    fp_new = relay.fingerprint(K1 + "X")
    assert r.json()["data"] == {"fingerprint": fp_new, "label": relay.maskKey(K1 + "X"),
                                "replaces": fp_old}
    keys = h.keys_of("epA")
    assert all(k["fingerprint"] != fp_old for k in keys)      # 旧指纹条目消失
    entry = next(k for k in keys if k["fingerprint"] == fp_new)
    # TC-R-4 修改路径缺省：name 沿用旧值、priority 沿用旧值（不重排）
    assert entry["name"] == "orig" and entry["priority"] == 3

    # 显式传值覆盖：name 显式 ""=清空、priority 显式=新值
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "name": "", "priority": 9,
                       "replaces_fingerprint": fp_new})
    assert r.status_code == 200
    entry = next(k for k in h.keys_of("epA") if k["fingerprint"] == fp_new)
    assert entry.get("name", "") == "" and entry["priority"] == 9


def test_rebuild_runtime_zeroed_eight_fields_tc_k4(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epB", "name": "k3new", "replaces_fingerprint": FP3})
    assert r.status_code == 200
    entry = next(k for k in h.keys_of("epB") if k["fingerprint"] == FP3)
    # 运行态归零八项（:215 _zero_key_state；两路径一致，TC-K-4）。落盘 Go
    # omitempty 口径：空串/零值字段省略，读回按缺省断言（_state_to_go_obj）。
    assert entry["cool_until"] == ZERO and entry.get("cool_kind", "") == ""
    assert entry.get("consec_fails", 0) == 0 and entry.get("success_count", 0) == 0
    assert entry.get("err_total", 0) == 0 and entry.get("last_err", "") == ""
    assert entry["last_success"] == ZERO and entry["last_used"] == ZERO


def test_rebuild_position_preserved_tc_r8(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    before = [k["fingerprint"] for k in h.keys_of("epA")]
    assert h.c.post("/api/panel/relay/key/add",
                    json={"endpoint": "epA", "name": "n", "replaces_fingerprint": FP1}) \
        .status_code == 200
    after = [k["fingerprint"] for k in h.keys_of("epA")]
    assert after == before  # 原位替换：缺省沿用旧 priority、位置保留（:214「不重排」）


# ---- TC-R-2：替换错误矩阵（404/400/409，旧条目不动）----


def test_rebuild_error_matrix_old_entry_untouched(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    snapshot = next(k for k in h.keys_of("epA") if k["fingerprint"] == FP1)

    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "replaces_fingerprint": "f" * 16})
    assert r.status_code == 404 and r.json()["error"]["code"] == "key_not_found"

    # 跨站改归属不做：指纹属 epA、endpoint 传 epB → 404 key_not_found（TC-R-3）
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epB", "replaces_fingerprint": FP1})
    assert r.status_code == 404 and r.json()["error"]["code"] == "key_not_found"

    # endpoint 不存在 → 404 endpoint_not_found（:197 错误矩阵两码按对象分）
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epZ", "replaces_fingerprint": FP1})
    assert r.status_code == 404 and r.json()["error"]["code"] == "endpoint_not_found"

    r = h.c.post("/api/panel/relay/key/add", json={"endpoint": "epA"})  # key 空且无替换
    assert r.status_code == 400 and "key" in r.json()["error"]["message"]

    # 新指纹撞已有条目（K2 在 epA）→ 409，旧条目不动（先查后删）
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "key": K2, "replaces_fingerprint": FP1})
    assert r.status_code == 409 and r.json()["error"]["code"] == "key_exists"
    now = next(k for k in h.keys_of("epA") if k["fingerprint"] == FP1)
    assert now == snapshot                      # TC-R-2：409 后旧条目字段逐项不变

    # 类型错 → 400（字段类型/范围错，:197）
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "key": 123, "replaces_fingerprint": FP1})
    assert r.status_code == 400 and "key" in r.json()["error"]["message"]
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "replaces_fingerprint": "zz"})
    assert r.status_code == 400 and "replaces_fingerprint" in r.json()["error"]["message"]


# ---- TC-K-2 / TC-R-5：审计两笔不变式（成功恰两行，非 update）----


def test_rebuild_audit_pair_two_lines_not_update(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    # 失败也落行：409 冲突 → 恰两行，行状态=调用状态（§3.4:249 + 统一写事件口径）
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "key": K2, "replaces_fingerprint": FP1})
    assert r.status_code == 409
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "key": K1 + "X", "replaces_fingerprint": FP1})
    assert r.status_code == 200
    fp_new = relay.fingerprint(K1 + "X")
    lines = h.audit_lines(relay_only=True)
    assert [(x["action"], x["target"], x["status"]) for x in lines] == \
        [("relay.key.remove", FP1, 409), ("relay.key.add", relay.fingerprint(K2), 409),
         ("relay.key.remove", FP1, 200), ("relay.key.add", fp_new, 200)]
    assert all("update" not in x["action"] for x in lines)   # 不许静默 update 形态
    assert K1 + "X" not in h.audit_path.read_text(encoding="utf-8")  # 审计无明文


# ---- TC-R-6：失败原子性（落盘 IO 失败 → 整体不变、旧条目保留、明文不丢）----


def test_rebuild_save_failure_rolls_back_tc_r6(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch)
    snapshot = h.keys_of("epA")
    h.fs.inject_error("write_bytes", None, OSError("disk full"))
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "key": K1 + "X", "name": "should-not-appear",
                       "replaces_fingerprint": FP1})
    assert r.status_code == 500
    assert h.keys_of("epA") == snapshot          # 盘：旧条目逐项保留（写失败未落盘）
    # 内存回滚：status 视图（读内存）里旧条目原样、无半截新条目
    assert _view(h, FP1)["name"] != "should-not-appear"
    assert _view(h, FP1)["label"] == relay.maskKey(K1)
    assert all(k["fingerprint"] != relay.fingerprint(K1 + "X") for k in h.keys_of("epA"))
    doc = h.doc()
    assert next(k for k in doc["endpoints"][0]["keys"]
                if k["fingerprint"] == FP1)["key"] == K1   # 明文不丢
    h.fs.clear_errors()
    # 回滚后可正常重试（无半截中间态）
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "name": "retry-ok", "replaces_fingerprint": FP1})
    assert r.status_code == 200
