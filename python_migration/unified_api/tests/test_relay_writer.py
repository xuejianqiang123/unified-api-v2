"""单写者纪律 + 并发写不覆盖 + 重启持久化（判据 2a-2c / 3a-3d / TC-R-9）。

执行口径：并发 = 真并发（多线程各自 TestClient 同刻打同一 app，Pool 锁真实
竞争）；重启 = 新 Pool 从盘重载（prod_server 启动路径同构，进程级真重启属 QA
验收层）；落盘断言一律 real=True（真实 OsFS，3c 读线程直接读真实文件）。
"""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

from relay_harness import K1, K2, K3, build

from python_migration.unified_api import relay, shadow_auth, writer_owner
from python_migration.unified_api.panel.relay_views import status_payload

FP1 = relay.fingerprint(K1)
FP3 = relay.fingerprint(K3)


def _par(h, payloads, path="/api/panel/relay/key/add") -> list[int]:
    """各自独立 TestClient 同刻发请求（真并发，Pool._lock 真实竞争）。"""
    def one(p):
        return h.login_client().post(path, json=p).status_code
    with ThreadPoolExecutor(max_workers=len(payloads)) as ex:
        return list(ex.map(one, payloads))


# ---- 判据 3a：10 并发 add 不同 key，无 lost update ----


def test_concurrent_add_distinct_keys_3a(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch, real=True)
    keys = [f"sk-CONC{i:013d}" for i in range(10)]
    codes = _par(h, [{"endpoint": "epA", "key": k} for k in keys])
    assert codes == [200] * 10
    fps = {k["fingerprint"] for e in h.doc()["endpoints"] for k in e["keys"]}
    assert all(relay.fingerprint(k) in fps for k in keys)   # 文件含 10 条新条目
    assert len(h.audit_lines(relay_only=True)) == 10


# ---- 判据 3b：10 并发 add 同一 key，恰 1 成功 ----


def test_concurrent_add_same_key_3b(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch, real=True)
    same = "sk-SAMEKEY000000001"
    codes = _par(h, [{"endpoint": "epA", "key": same}] * 10)
    assert sorted(codes) == [200] + [409] * 9               # 恰 1×200、余 key_exists
    rows = h.audit_lines(relay_only=True)
    assert sorted(r["status"] for r in rows) == [200] + [409] * 9
    assert sum(1 for k in h.keys_of("epA")
               if k["fingerprint"] == relay.fingerprint(same)) == 1


# ---- 判据 3c：写窗口内读文件恒为完整合法 JSON（tmp+rename 原子）----


def test_concurrent_read_always_valid_json_3c(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch, real=True)
    real_path = tmp_path / "data" / "relay.json"
    done = threading.Event()
    stats = {"reads": 0, "bad": 0}

    def reader():
        while not done.is_set():
            try:
                raw = real_path.read_text(encoding="utf-8")
            except OSError:
                continue   # Windows 共享瞬态（读侧打不开≠半截），不计坏读
            try:
                json.loads(raw)
            except Exception:
                stats["bad"] += 1
            stats["reads"] += 1

    t = threading.Thread(target=reader)
    t.start()
    keys = [f"sk-READ{i:013d}" for i in range(10)]
    codes = _par(h, [{"endpoint": "epB", "key": k} for k in keys])
    done.set()
    t.join()
    assert codes == [200] * 10
    assert stats["reads"] > 0 and stats["bad"] == 0         # json.loads 失败计数=0


# ---- 判据 3d：单写者护栏（不变式 + 503 fail-closed）----


def test_single_writer_guard_3d(tmp_path, monkeypatch):
    assert writer_owner.check_single_writer([]) is True          # 3d-1 常态恒真
    assert writer_owner.check_single_writer(["python"]) is True
    assert writer_owner.check_single_writer(["go", "python"]) is False
    assert writer_owner.check_single_writer(["rust"]) is False

    h = build(tmp_path, monkeypatch, writer="go")                # 3d-2 非写者进程
    r = h.c.post("/api/panel/relay/key/add",
                 json={"endpoint": "epA", "key": "sk-BLOCKED000000001"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "writer_not_owner"
    rows = h.audit_lines(relay_only=True)                        # 失败也落行
    assert len(rows) == 1 and rows[0]["status"] == 503

    # 影子实例（state_file 空）同拒：双条件 fail-closed 的第二条腿
    h2 = build(tmp_path, monkeypatch, writer="python", state_file="")
    r = h2.c.post("/api/panel/relay/key/add",
                  json={"endpoint": "epA", "key": "sk-SHADOW0000000001"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "writer_not_owner"


# ---- 判据 2a-2c：重启持久化一致（盘重载）----


def test_restart_persistence_2a_2c(tmp_path, monkeypatch):
    # /status 鉴权走 shadow_auth.load_api_key（只读仓库 config.json，fail-closed），
    # 与 ProdConfig.api_key 不同源；测试口径 monkeypatch 注入假 key
    # （test_prod_gateway / test_activity_log 同款，不碰生产 config.json）。
    monkeypatch.setattr(shadow_auth, "load_api_key", lambda: "test-api-key")
    h = build(tmp_path, monkeypatch, real=True)
    assert h.c.post("/api/panel/relay/key/add",
                    json={"endpoint": "epA", "key": "sk-RESTART000000001"}).status_code == 200
    before_status = h.c.get("/api/panel/relay/status").json()["data"]   # 2a 逐 key 快照
    before_health = h.pool.health()                                     # 2a healthy/total
    gw = h.c.get("/status",
                 headers={"Authorization": "Bearer test-api-key"}).json()["relay"]
    assert (gw["healthy"], gw["total"]) == before_health                # 两处取值同源

    pool2 = h.restart_pool()                                            # 2b 重启（盘重载）
    assert pool2.health() == before_health                              # healthy/total 不虚增
    assert status_payload(pool2) == before_status                       # 逐 key 全字段一致
    k3raw = next(k for k in h.keys_of("epB") if k["fingerprint"] == FP3)
    assert k3raw["cool_until"] == "2099-01-01T00:00:00+08:00"           # 冷却不被重启清零
    assert k3raw["cool_kind"] == "transient"                            # cool_kind 一并保留
    assert all(k.get("disabled") is True for k in h.keys_of("epA")
               if k["fingerprint"] == relay.fingerprint(K2))            # disabled 保持

    # 2c：冷却中 key 重启后仍不被 pick
    picked = set()
    for _ in range(8):
        got = pool2.pick()
        if got is not None:
            picked.add(got["fp"])
    assert FP3 not in picked and picked                                # healthy/total 不虚增


# ---- TC-R-9：并发重建同一 replaces_fingerprint，恰 1 胜者 ----


def test_concurrent_rebuild_one_winner_tc_r9(tmp_path, monkeypatch):
    h = build(tmp_path, monkeypatch, real=True)
    news = [f"sk-R9{i:015d}" for i in range(10)]
    codes = _par(h, [{"endpoint": "epA", "key": k, "replaces_fingerprint": FP1}
                     for k in news])
    assert sorted(codes) == [200] + [404] * 9        # 恰 1×200、余 key_not_found
    fps = {k["fingerprint"] for k in h.keys_of("epA")}
    winner = [relay.fingerprint(k) for k in news if relay.fingerprint(k) in fps]
    assert len(winner) == 1 and FP1 not in fps       # 落盘恰一次重建痕迹
    rows = h.audit_lines(relay_only=True)
    ok_rows = [r for r in rows if r["status"] == 200]
    # 胜者审计恰两行（remove=旧指纹 + add=新指纹）；败者每调用 2 行 404
    # （统一写事件口径：一次重建调用 = 删+增 2 行，失败也落行 §3.4:249）
    assert [(r["action"], r["target"]) for r in ok_rows] == \
        [("relay.key.remove", FP1), ("relay.key.add", winner[0])]
    assert len(rows) == 20
